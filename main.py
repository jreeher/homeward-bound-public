"""
main.py — garage door monitor.

Reads the A112x Hall sensor (same pin/logic as the original working version)
and reports state to the Railway backend. Railway now owns the alert
decision — including the "only alert if open after 9pm" logic — so this
device no longer talks to Telegram directly and no longer needs to track
local time.

Watchdog (added Dec 2026): the board once froze for weeks until it was
unplugged. A hardware watchdog now resets the board if the main loop stops
running for WDT_TIMEOUT_MS, and the board also resets itself if it hasn't
managed a successful report for NO_REPORT_RESET_S (e.g. a network stack that
is stuck but not crashed). After either reset, boot.py runs as normal.

Update check (added Dec 2026): besides the check boot.py does at startup,
the board checks the OTA manifest every OTA_CHECK_INTERVAL_S while running.
If a newer version is there, ota_updater downloads it and resets the board,
so a fix pushed to GitHub arrives within a day without unplugging it.

Startup report (added Dec 2026): every report includes the code version
(from version.txt, which ota_updater writes), and the first successful report
after each boot also says why the board restarted. The backend sends a
Telegram message for that first report, so an OTA update (or a watchdog
restart) shows up without needing Thonny.

Note: once started, the ESP32 watchdog can't be stopped. If you stop this
script in Thonny, the board will reset itself within WDT_TIMEOUT_MS.
"""

import machine
import network
import urequests
import ujson
import time
import gc
import config
from machine import Pin

HALL_SENSOR_PIN = 32        # unchanged from the original working setup
POLL_INTERVAL_S = 60        # matches original CHECK_INTERVAL
HEARTBEAT_INTERVAL_S = 300  # send a status ping even with no change, every 5 min
ERROR_LOG_FILE = "error_log.txt"

# Longest stretch without a feed is one Wi-Fi connect call plus one HTTP post
# (10 s timeout, plus DNS), well under a minute. 3 minutes leaves lots of room.
WDT_TIMEOUT_MS = 180000
NO_REPORT_RESET_S = 1800    # reset if no report has succeeded for 30 min
STARTUP_WIFI_RETRY_S = 30   # wait this long before rebooting if Wi-Fi is down at startup
OTA_CHECK_INTERVAL_S = 86400  # check GitHub for a newer main.py once a day

wdt = None  # created in main()

# Same pin config and polarity as the original: value() == 0 means open.
hall_sensor = Pin(HALL_SENSOR_PIN, Pin.IN, Pin.PULL_DOWN)
wlan = network.WLAN(network.STA_IF)


def feed():
    if wdt is not None:
        wdt.feed()


def sleep_fed(seconds):
    """time.sleep that keeps feeding the watchdog."""
    end = time.ticks_add(time.ticks_ms(), int(seconds * 1000))
    while time.ticks_diff(end, time.ticks_ms()) > 0:
        feed()
        time.sleep(1)
    feed()


def log_error(msg):
    print("ERROR:", msg)
    try:
        with open(ERROR_LOG_FILE, "a") as f:
            f.write("{}: {}\n".format(time.time(), msg))
    except Exception as e:
        print("Could not write to error log:", e)


def ensure_wifi():
    if wlan.isconnected():
        return True
    try:
        wlan.active(True)
        wlan.connect(config.WIFI_SSID, config.WIFI_PASSWORD)
        start = time.time()
        while not wlan.isconnected():
            if time.time() - start > 15:
                log_error("wifi reconnect timed out")
                return False
            feed()
            time.sleep(0.5)
        print("WiFi connected:", wlan.ifconfig())
        return True
    except Exception as e:
        log_error("wifi reconnect failed: " + str(e))
        return False


def read_version():
    try:
        with open("version.txt") as f:
            return int(f.read().strip())
    except Exception:
        return None


def get_reset_reason():
    """Why the board last restarted, as a short code for the backend."""
    try:
        cause = machine.reset_cause()
    except Exception:
        return "unknown"
    names = (
        ("PWRON_RESET", "power_on"),
        ("HARD_RESET", "hard_reset"),
        ("WDT_RESET", "watchdog"),
        ("DEEPSLEEP_RESET", "deep_sleep"),
        ("SOFT_RESET", "software"),
    )
    for attr, label in names:
        if cause == getattr(machine, attr, object()):
            return label
    return "unknown"


CODE_VERSION = read_version()
BOOT_REASON = get_reset_reason()
boot_reported = False


def check_for_ota_update():
    """Same check boot.py runs at startup. If there's a newer version,
    ota_updater swaps in the new main.py and resets the board (it never
    returns in that case). The fetches have 10-15 s timeouts, far inside
    the watchdog timeout."""
    manifest_url = getattr(config, "OTA_MANIFEST_URL", None)
    if not manifest_url:
        return
    if not ensure_wifi():
        return
    try:
        import ota_updater
        feed()
        ota_updater.check_and_apply(manifest_url)
    except Exception as e:
        log_error("OTA check failed: " + str(e))
    feed()


def read_hall_sensor():
    """Returns True if door is open. Same polarity as the original:
    value() == 0 -> open."""
    return hall_sensor.value() == 0


def report_status(state):
    global boot_reported
    if not ensure_wifi():
        return False

    payload = {
        "device": config.DEVICE_NAME,
        "state": state,
        "timestamp": time.time(),
        "wifi_rssi": wlan.status("rssi") if hasattr(wlan, "status") else None,
        "free_mem": gc.mem_free(),
        "version": CODE_VERSION,
    }
    if not boot_reported:
        payload["boot_reason"] = BOOT_REASON

    try:
        resp = urequests.post(
            config.RAILWAY_STATUS_URL,
            headers={
                "Content-Type": "application/json",
                "X-Device-Secret": config.DEVICE_SECRET,
            },
            data=ujson.dumps(payload),
            timeout=10,
        )
        ok = resp.status_code == 200
        if ok:
            boot_reported = True
        if not ok:
            log_error("status report got HTTP {}: {}".format(resp.status_code, resp.text))
        resp.close()
        return ok
    except Exception as e:
        log_error("status report failed: " + str(e))
        return False


def main():
    global wdt
    print("Garage Door Sensor Starting...")

    wdt = machine.WDT(timeout=WDT_TIMEOUT_MS)
    feed()

    if not ensure_wifi():
        # e.g. after a power cut the router can come up slower than the
        # board: reboot and try again rather than sitting idle forever
        log_error("Cannot proceed without WiFi connection, rebooting in {}s".format(STARTUP_WIFI_RETRY_S))
        sleep_fed(STARTUP_WIFI_RETRY_S)
        machine.reset()

    last_state = None
    last_heartbeat = 0
    last_success_ms = time.ticks_ms()
    last_ota_check_ms = time.ticks_ms()  # boot.py just checked

    print("Monitoring started...")

    while True:
        if time.ticks_diff(time.ticks_ms(), last_success_ms) > NO_REPORT_RESET_S * 1000:
            log_error("no successful report for {}s, rebooting".format(NO_REPORT_RESET_S))
            time.sleep(1)
            machine.reset()

        try:
            feed()
            is_open = read_hall_sensor()
            state = "open" if is_open else "closed"
            print("Door state:", state)
            now = time.time()

            state_changed = state != last_state
            heartbeat_due = (now - last_heartbeat) >= HEARTBEAT_INTERVAL_S

            if state_changed or heartbeat_due:
                success = report_status(state)
                if success:
                    last_state = state
                    last_heartbeat = now
                    last_success_ms = time.ticks_ms()
                # if it failed, last_state stays unchanged so a real state
                # change keeps retrying to report next loop

            if time.ticks_diff(time.ticks_ms(), last_ota_check_ms) > OTA_CHECK_INTERVAL_S * 1000:
                last_ota_check_ms = time.ticks_ms()
                gc.collect()
                check_for_ota_update()

            gc.collect()
            sleep_fed(POLL_INTERVAL_S)

        except Exception as e:
            log_error("main loop error: " + str(e))
            sleep_fed(POLL_INTERVAL_S)


if __name__ == "__main__":
    main()
