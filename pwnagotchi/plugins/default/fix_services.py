import logging
import re
import subprocess
import time
import random
from io import TextIOWrapper
import os

import pwnagotchi
from pwnagotchi import plugins

import pwnagotchi.ui.faces as faces
from pwnagotchi.bettercap import Client

from pwnagotchi.ui.components import Text
from pwnagotchi.ui.view import BLACK
import pwnagotchi.ui.fonts as fonts

BRCM_REBOOT_STATE_FILE = "/root/.pwnagotchi-brcm-reboot-state"
BRCM_REBOOT_WINDOW_SECS = 1800
BRCM_REBOOT_MAX_IN_WINDOW = 3


def _should_reboot_for_brcm_wedge():
    """Tracks brcm-wedge-triggered reboots in a state file shared with
    pwnlib's reload_brcm() (same path/format), so both reboot triggers share
    one budget instead of each independently rebooting up to their own
    limit. Returns False once this would be the 4th+ occurrence within the
    window, so a recurring wedge eventually gives up and leaves wifi
    degraded instead of rebooting indefinitely."""
    now = time.time()
    count = 0
    last = 0.0
    try:
        with open(BRCM_REBOOT_STATE_FILE) as f:
            parts = f.read().split()
            count = int(parts[0])
            last = float(parts[1])
    except Exception:
        count = 0
        last = 0.0

    if now - last > BRCM_REBOOT_WINDOW_SECS:
        count = 0

    count += 1
    try:
        with open(BRCM_REBOOT_STATE_FILE, "w") as f:
            f.write("%d %d" % (count, int(now)))
    except Exception:
        pass

    return count <= BRCM_REBOOT_MAX_IN_WINDOW


class FixServices(plugins.Plugin):
    __author__ = 'jayofelony'
    __version__ = '1.0.1'
    __license__ = 'GPL3'
    __description__ = 'Fix blindness, firmware crashes and brain not being loaded. Auto-disables for external WiFi adapters.'
    __name__ = 'Fix_Services'
    __help__ = """
    Reload brcmfmac module when blindbug is detected, instead of rebooting. Adapted from WATCHDOG.
    Automatically disables itself when an external WiFi adapter is detected instead of the onboard brcmfmac chip.
    """

    def __init__(self):
        self.options = dict()
        self.pattern = re.compile(r'ieee80211 phy0: brcmf_cfg80211_add_iface: iface validation failed: err=-95')
        self.pattern2 = re.compile(r'wifi error while hopping to channel')
        self.pattern3 = re.compile(r'Firmware has halted or crashed')
        self.pattern4 = re.compile(r'error 400: could not find interface wlan0mon')
        self.pattern7 = re.compile(r'ieee80211 phy0: _brcmf_set_multicast_list: Setting allmulti failed, -110')
        # Replaces the old pattern5/pattern6 ('fatal error: concurrent map
        # iteration and map write' / 'panic: runtime error'), which detected a
        # bettercap crash by looking for its death rattle in the log. Two
        # measured reasons that does not work:
        #
        #  - bettercap does not always print one. It was seen twice exiting
        #    with status 2 and writing nothing at all, so there was no line to
        #    match and pwnagotchi carried on against the replacement process.
        #  - even when it does print, on_epoch only reads the last 10 lines of
        #    bettercap.log, and during injection those are all "could not
        #    inject WiFi packet: send: Resource temporarily unavailable" -
        #    81% of that file on the test device. A panic scrolls out of the
        #    window in well under a second, so the check is blind exactly when
        #    the device is busy.
        #
        # The PID is the process identity, needs no cooperation from bettercap
        # and cannot be drowned out by log volume.
        self._last_bettercap_pid = None
        self.isReloadingMon = False
        self.connection = None
        self.LASTTRY = 0
        self.is_disabled = self._check_external_adapter()

    def _check_external_adapter(self): 
        """
        Check if an external WiFi adapter is being used instead of the onboard brcmfmac chip.
        Returns True if external adapter detected (plugin should be disabled), False otherwise.
        """
        try:
            # Check if wlan0 interface exists and get its driver
            interfaces = os.listdir("/sys/class/net/")

            # Look for wlan0 interface
            if 'wlan0' in interfaces:
                try:
                    # Get the driver name for wlan0
                    # If it's not brcmfmac, it's an external adapter
                    driver_path = "/sys/class/net/wlan0/device/driver"
                    if os.path.exists(driver_path):
                        driver_link = os.readlink(driver_path)
                        driver_name = os.path.basename(driver_link)
                        
                        logging.info(f"[Fix_Services] Detected WiFi driver: {driver_name}")
                        
                        if driver_name != "brcmfmac":
                            logging.info(f"[Fix_Services] External WiFi adapter detected ({driver_name}). Plugin will be disabled.")
                            return True
                        else:
                            logging.info("[Fix_Services] Onboard brcmfmac detected. Plugin will remain active.")
                            return False
                    else:
                        lsmod_output = subprocess.check_output(["lsmod"], text=True)
                        if "brcmfmac" in lsmod_output:
                            logging.info("[Fix_Services] brcmfmac module detected via lsmod. Plugin will remain active.")
                            return False
                        else:
                            logging.info("[Fix_Services] brcmfmac module not found. External adapter likely in use. Plugin will be disabled.")
                            return True

                except Exception as e:
                    logging.warning(f"[Fix_Services] Error checking driver: {e}. Assuming external adapter. Plugin will be disabled.")
                    return True
            else:
                logging.warning("[Fix_Services] wlan0 interface not found. Plugin will be disabled.")
                return True
                
        except Exception as e:
            logging.error(f"[Fix_Services] Error detecting WiFi adapter: {e}. Plugin will be disabled.")
            return True

    def on_loaded(self):
        """
        Gets called when the plugin gets loaded
        """
        if self.is_disabled:
            logging.info("[Fix_Services] plugin loaded but disabled due to external WiFi adapter.")
            return
        logging.info("[Fix_Services] plugin loaded.")

    def on_ready(self, agent):
        if self.is_disabled:
            return
        last_lines = ''.join(list(TextIOWrapper(subprocess.Popen(['journalctl', '-n10', '-k'],
                                                                 stdout=subprocess.PIPE).stdout))[-10:])
        try:
            cmd_output = subprocess.check_output(["ip", "link", "show", "wlan0mon"])
            logging.debug("[Fix_Services ip link show wlan0mon]: %s" % repr(cmd_output))
            if ",UP," in str(cmd_output):
                logging.debug("wlan0mon is up.")

        except Exception as err:
            logging.error("[Fix_Services ip link show wlan0mon]: %s" % repr(err))
            try:
                self._tryTurningItOffAndOnAgain(agent)
            except Exception as err:
                logging.error("[Fix_Services OffNOn]: %s" % repr(err))

    # bettercap sys_log event
    # search syslog events for the brcmf channel fail, and reset when it shows up
    # apparently this only gets messages from bettercap going to syslog, not from syslog
    def on_bcap_sys_log(self, agent, event):
        if self.is_disabled:
            return
        # bettercap sys.log events are not guaranteed to carry a string
        # Message - a malformed/partial event (common while the radio is
        # wedged and bettercap is spewing errors) has it missing or None,
        # and re.search() then raised "expected string or bytes", killing
        # the recovery path exactly when it was needed.
        data = event.get('data') if isinstance(event, dict) else None
        message = data.get('Message') if isinstance(data, dict) else None
        if not isinstance(message, str):
            return
        if re.search('wifi error while hopping to channel', message):
            # Observed only - deliberately no recovery action here.
            #
            # This used to run "wifi.recon off; wifi.recon on". That flip was
            # never a recovery: "wifi.recon off" takes wlan0mon down, bettercap
            # does not bring it back up, and the following "wifi.recon on" fails
            # with "error while activating handle: Interface Not Up". Measured on
            # a Pi Zero 2 W - after the flip, nothing in userspace could re-create
            # the monitor vif (-95 from "iw phy ... interface add", including via
            # monstart) while the firmware was provably healthy, so a benign
            # transient was converted into a permanently dead radio. That is the
            # "SYSLOG wifi.recon flip fail" loop from the field logs.
            #
            # The trigger is also close to extinct: 180 channel hops on nexmon
            # 1654e185 produced zero of the -110 timeouts this pattern matches,
            # against the ~3% rate measured previously.
            #
            # A genuine wedge is still recovered - on_epoch's kernel/bettercap
            # log patterns call _tryTurningItOffAndOnAgain, which goes through
            # monstop/monstart and so through reload_brcm. This handler stays
            # only so the hop error remains visible if it ever returns.
            logging.debug("[Fix_Services]SYSLOG MATCH (no action taken): %s" % message)

    def on_epoch(self, agent, epoch, epoch_data):
        if self.is_disabled:
            return
        last_lines = ''.join(list(TextIOWrapper(subprocess.Popen(['journalctl', '-n10', '-k'],
                                                                 stdout=subprocess.PIPE).stdout))[-10:])
        other_last_lines = ''.join(list(TextIOWrapper(subprocess.Popen(['journalctl', '-n10'],
                                                                       stdout=subprocess.PIPE).stdout))[-10:])
        other_other_last_lines = ''.join(
            list(TextIOWrapper(subprocess.Popen(['tail', '-n10', '/etc/pwnagotchi/log/pwnagotchi.log'],
                                                stdout=subprocess.PIPE).stdout))[-10:])
        # bettercap.service now writes its own stdout/stderr to a dedicated
        # file instead of only the journal - patterns that match bettercap's
        # own log lines (hopping warnings, panics) need to read from there.
        # Patterns 5/6 previously checked pwnagotchi.log for these, which
        # never actually contained bettercap's own output.
        bettercap_last_lines = ''.join(
            list(TextIOWrapper(subprocess.Popen(['tail', '-n10', '/etc/pwnagotchi/log/bettercap.log'],
                                                stdout=subprocess.PIPE).stdout))[-10:])
        # Sample bettercap's identity every epoch, whether or not the cooldown
        # below lets us act on it, so the stored PID never goes stale.
        current_bettercap_pid = self._bettercap_pid()
        bettercap_restarted = (self._last_bettercap_pid is not None
                               and current_bettercap_pid is not None
                               and current_bettercap_pid != self._last_bettercap_pid)
        if current_bettercap_pid is not None:
            self._last_bettercap_pid = current_bettercap_pid

        # don't check if we ran a reset recently
        logging.debug("[Fix_Services]**** epoch")
        if time.time() - self.LASTTRY > 180:
            # get last 10 lines
            display = agent.view()

            logging.debug("[Fix_Services]**** checking")
            if len(self.pattern.findall(last_lines)) >= 1:
                subprocess.check_output(["monstop"])
                subprocess.check_output(["monstart"])
                display.set('status', 'Wifi channel stuck. Restarting recon.')
                display.update(force=True)
                self.LASTTRY = time.time()
                # monstop/monstart above already cycled reload_brcm() and
                # recreated wlan0mon - restarting bettercap here too would be
                # a second full driver reload for the same event
                pwnagotchi.restart("AUTO", restart_bettercap=False)

            # Look for pattern 2
            elif len(self.pattern2.findall(bettercap_last_lines)) >= 5:
                logging.debug("[Fix_Services]**** Should trigger a reload of the wlan0mon device:\n%s" % last_lines)
                if hasattr(agent, 'view'):
                    display.set('status', 'Wifi channel stuck. Restarting recon.')
                    display.update(force=True)
                logging.debug('[Fix_Services] Wifi channel stuck. Restarting recon.')

                # Was a "wifi.recon off; wifi.recon on" flip. That is not a
                # recovery - "wifi.recon off" drops wlan0mon and bettercap never
                # brings it back, so the flip leaves the radio dead (see
                # on_bcap_sys_log for the measurement). Go through the same path
                # pattern 3 uses instead: monstop/monstart, which reloads
                # brcmfmac when the monitor vif cannot be re-created.
                self._tryTurningItOffAndOnAgain(agent)

            # Look for pattern 3
            elif len(self.pattern3.findall(other_last_lines)) >= 1:
                logging.debug("[Fix_Services] Firmware has halted or crashed. Restarting wlan0mon.")
                if hasattr(agent, 'view'):
                    display.set('status', 'Firmware has halted or crashed. Restarting wlan0mon.')
                    display.update(force=True)
                try:
                    # Run the monstart command to restart wlan0mon
                    cmd_output = subprocess.check_output(["monstart"])
                    logging.debug("[Fix_Services monstart]: %s" % repr(cmd_output))
                except Exception as err:
                    logging.error("[Fix_Services monstart]: %s" % repr(err))

            # Look for pattern 4
            elif len(self.pattern4.findall(other_other_last_lines)) >= 3:
                logging.debug("[Fix_Services] wlan0 is down!")
                if hasattr(agent, 'view'):
                    display.set('status', 'Restarting wlan0 now!')
                    display.update(force=True)
                try:
                    # Run the monstart command to restart wlan0mon
                    cmd_output = subprocess.check_output(["monstart"])
                    logging.debug("[Fix_Services monstart]: %s" % repr(cmd_output))
                except Exception as err:
                    logging.error("[Fix_Services monstart]: %s" % repr(err))

            # bettercap was replaced by a different process since the last
            # epoch, so it crashed and systemd restarted it (Restart=always).
            #
            # This has to be acted on even though the radio is fine: every
            # bettercap setting pwnagotchi applies - wifi.interface, ap.ttl,
            # sta.ttl, rssi.min, handshakes.file, skip-broken - plus whether
            # recon is even running, lives in that process and is gone with it.
            # agent.start() applies them exactly once, from cli.py, and the
            # event poller silently reconnects its websocket to the new process
            # without re-applying anything. Left alone, pwnagotchi keeps
            # running against a bettercap on caplet defaults with recon off,
            # looking healthy and seeing nothing.
            elif bettercap_restarted:
                logging.warning("[Fix_Services] bettercap restarted (pid -> %s), "
                                "its session settings are gone; restarting pwnagotchi"
                                % current_bettercap_pid)
                if hasattr(agent, 'view'):
                    display.set('status', 'Restarting pwnagotchi!')
                    display.update(force=True)
                # pwnagotchi.restart() already restarts bettercap
                # (default restart_bettercap=True) - an explicit restart here
                # too would be a second full driver reload for the same event
                pwnagotchi.restart("AUTO")

            # Look for pattern 7
            elif len(self.pattern7.findall(other_other_last_lines)) >= 1:
                logging.debug("[Fix_Services] Monitor mode failed!")
                # Was a "wifi.recon off; wifi.recon on" flip. That is not a
                # recovery - "wifi.recon off" drops wlan0mon and bettercap never
                # brings it back, so the flip leaves the radio dead (see
                # on_bcap_sys_log for the measurement). Go through the same path
                # pattern 3 uses instead: monstop/monstart, which reloads
                # brcmfmac when the monitor vif cannot be re-created.
                self._tryTurningItOffAndOnAgain(agent)
            else:
                print("logs look good")

    def logPrintView(self, level, message, ui=None, displayData=None, force=True):
        try:
            if level == "error":
                logging.error(message)
            elif level == "warning":
                logging.warning(message)
            elif level == "debug":
                logging.debug(message)
            else:
                logging.debug(message)

            if ui:
                ui.update(force=force, new_data=displayData)
            elif displayData and "status" in displayData:
                print(displayData["status"])
            else:
                print("[%s] %s" % (level, message))
        except Exception as err:
            logging.error("[logPrintView] ERROR %s" % repr(err))

    def _bettercap_pid(self):
        """bettercap's current main PID as a string, or None if unknown.

        None means "could not tell" (unit missing, systemctl failed, service
        stopped) and is deliberately never treated as a restart - only a
        change between two known PIDs is.
        """
        try:
            out = subprocess.check_output(
                ["systemctl", "show", "-p", "MainPID", "--value", "bettercap"],
                stderr=subprocess.DEVNULL).decode("utf-8", "replace").strip()
        except Exception as err:
            logging.debug("[Fix_Services] could not read bettercap MainPID: %s" % repr(err))
            return None
        return out if out.isdigit() and out != "0" else None

    def _tryTurningItOffAndOnAgain(self, connection):
        if self.is_disabled:
            return
        # avoid overlapping restarts, but allow it if it's been a while
        # (in case the last attempt failed before resetting "isReloadingMon")
        if self.isReloadingMon and (time.time() - self.LASTTRY) < 180:
            logging.debug("[Fix_Services] Duplicate attempt ignored")
            return

        self.isReloadingMon = True
        self.LASTTRY = time.time()

        if hasattr(connection, 'view'):
            display = connection.view()
            if display:
                display.update(force=True, new_data={"status": "I'm blind! Try turning it off and on again",
                                                     "face": faces.BORED})
        else:
            display = None

        try:
            result = connection.run("wifi.recon off")
            if "success" in result:
                self.logPrintView("info", "[Fix_Services] wifi.recon off: %s!" % repr(result),
                                  display, {"status": "Wifi recon paused!", "face": faces.COOL})
                time.sleep(2)
            else:
                self.logPrintView("warning", "[Fix_Services] wifi.recon off: FAILED: %s" % repr(result),
                                  display, {"status": "Recon was busted (probably)",
                                            "face": random.choice((faces.BROKEN, faces.DEBUG))})
        except Exception as err:
            logging.error("[Fix_Services wifi.recon off] error  %s" % (repr(err)))

        # monstop/monstart go through pwnlib's stop_monitor_interface /
        # start_monitor_interface, which already retry the brcmfmac module
        # reload and, if the SDIO backplane itself has wedged, reboot as a
        # last resort - no need to duplicate that modprobe-cycling logic
        # here anymore.
        logging.debug("[Fix_Services] recon paused. Now reloading wlan0mon via monstop/monstart")

        try:
            cmd_output = subprocess.check_output(["monstop"])
            self.logPrintView("info", "[Fix_Services] wlan0mon down and deleted: %s" % cmd_output,
                              display, {"status": "wlan0mon d-d-d-down!", "face": faces.BORED})
        except Exception as nope:
            logging.error("[Fix_Services monstop] %s" % nope)

        try:
            cmd_output = subprocess.check_output(["monstart"])
            self.logPrintView("info", "[Fix_Services] monstart: %s" % cmd_output)
        except Exception as err:
            logging.error("[Fix_Services monstart] %s" % repr(err))

        try:
            subprocess.check_output(["ip", "link", "show", "wlan0mon"])
            self.logPrintView("info", "[Fix_Services] wlan0mon back up", display,
                              {"status": "And back on again...", "face": faces.INTENSE})
            try:
                result = connection.run("set wifi.interface wlan0mon")
                if "success" not in result:
                    logging.debug("[Fix_Services] set wifi.interface wlan0mon failed? %s" % repr(result))
            except Exception as err:
                logging.debug("[Fix_Services] set wifi.interface wlan0mon except: %s" % repr(err))
        except Exception as err:
            logging.error("[Fix_Services] wlan0mon still missing after monstart: %s" % repr(err))
            if display:
                display.update(force=True, new_data={"status": "Still blind...", "face": faces.BROKEN})

        time.sleep(10)  # give it a bit before restarting recon in bettercap
        self.isReloadingMon = False

        logging.debug("[Fix_Services] re-enable recon")
        try:
            result = connection.run("wifi.clear; wifi.recon on")

            if "success" in result:  # and result["success"] is True:
                if display:
                    display.update(force=True, new_data={"status": "I can see again! (probably)",
                                                         "face": faces.HAPPY})
                else:
                    print("I can see again")
                logging.debug("[Fix_Services] wifi.recon on")
                self.LASTTRY = time.time() + 120  # 2-minute pause until next time.
            else:
                logging.error("[Fix_Services] wifi.recon did not start up")
                self.LASTTRY = time.time() - 300  # failed, so try again ASAP
                self.isReloadingMon = False

        except Exception as err:
            logging.error("[Fix_Services wifi.recon on] %s" % repr(err))
            if _should_reboot_for_brcm_wedge():
                pwnagotchi.reboot()
            else:
                logging.critical(
                    "[Fix_Services] brcm chip keeps wedging (%d+ times in the last %ds), giving up on auto-reboot - wifi will stay degraded until manual intervention",
                    BRCM_REBOOT_MAX_IN_WINDOW, BRCM_REBOOT_WINDOW_SECS)

    # called to setup the ui elements
    def on_ui_setup(self, ui):
        if self.is_disabled:
            return
        with ui._lock:
            # add custom UI elements
            if "position" in self.options:
                pos = self.options['position'].split(',')
                pos = [int(x.strip()) for x in pos]
            else:
                pos = (ui.width() / 2 + 35, ui.height() - 11)

            logging.debug("Got here")

    # called when the ui is updated
    def on_ui_update(self, ui):
        if self.is_disabled:
            return
        return

    def on_unload(self, ui):
        return


# run from command line to brute force a reload
if __name__ == "__main__":
    print("Performing brcmfmac reload and restart wlan0mon in 5 seconds...")
    fb = FixServices()

    data = {'Message': "kernel: brcmfmac: brcmf_cfg80211_nexmon_set_channel: Set Channel failed: chspec=1234"}
    event = {'data': data}

    agent = Client('localhost', port=8081, username="pwnagotchi", password="pwnagotchi")

    time.sleep(2)
    print("3 seconds")
    time.sleep(3)
    fb.on_epoch(agent, event, None)
    # fb._tryTurningItOffAndOnAgain(agent)
