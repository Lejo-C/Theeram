"""Isolated SMS transport for the SIMCom A7670C module.

The rest of THEERAM only calls SMSGateway.send_sms(). In TEST_MODE every
message goes to config.TEST_PHONE_NUMBER through a local mock transport, so no
real emergency line can receive an SMS. Hardware serial I/O stays in
_serial_send(). When no COM port is attached the gateway falls back to the
simulation transport and reports serial_connected = False.
"""

import threading
import time

import config


class SMSGateway:
    def __init__(self, test_mode=None, serial_port=None, baud_rate=None, online=True):
        self.test_mode = config.TEST_MODE if test_mode is None else bool(test_mode)
        self.serial_port = serial_port or config.SERIAL_PORT
        self.baud_rate = baud_rate or config.BAUD_RATE
        self.online = bool(online)       # False simulates a cellular dead zone
        self.serial_connected = False
        self._serial = None
        self._serial_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._listener_thread = None
        self.sent_log = []               # in-memory audit of successful sends
        self._log_lock = threading.Lock()
        if not self.test_mode:
            self._try_open_serial()

    # ------------------------------------------------------------------
    # Serial connection (hardware mode only)
    # ------------------------------------------------------------------
    def _try_open_serial(self):
        """Try to open the COM port. Never raises when hardware is absent."""
        try:
            import serial  # pyserial
            port = serial.Serial(
                port=self.serial_port,
                baudrate=self.baud_rate,
                timeout=config.SERIAL_TIMEOUT_SEC,
            )
            self._serial = port
            self.serial_connected = True
            self._init_modem()
        except Exception as exc:  # serial.SerialException, OSError, ImportError
            self._serial = None
            self.serial_connected = False
            self._serial_error = str(exc)
        else:
            self._serial_error = None

    def _init_modem(self):
        """Put the SIMCom module into SMS text mode."""
        try:
            self._serial.write(b"AT\r")
            time.sleep(0.2)
            self._serial.write(b"AT+CMGF=1\r")
            time.sleep(0.2)
            self._serial.reset_input_buffer()
        except Exception:
            self.serial_connected = False

    def _close_serial(self):
        with self._serial_lock:
            if self._serial is not None:
                try:
                    self._serial.close()
                except Exception as exc:
                    self._serial_error = f"serial close failed: {exc}"
                self._serial = None
            self.serial_connected = False

    def _serial_send(self, phone: str, text: str) -> bool:
        """Send one SMS through the SIMCom module in text mode. Hardware only."""
        if self._serial is None:
            return False
        try:
            with self._serial_lock:
                self._serial.write(b"AT+CMGF=1\r")
                time.sleep(0.1)
                cmd = f'AT+CMGS="{phone}"\r'.encode("ascii")
                self._serial.write(cmd)
                time.sleep(0.2)
                self._serial.write(text.encode("ascii", errors="replace") + b"\x1a")
                time.sleep(0.2)
                # Read until OK or ERROR, bounded by timeout.
                deadline = time.time() + 5.0
                buf = b""
                while time.time() < deadline:
                    chunk = self._serial.read(64)
                    if chunk:
                        buf += chunk
                        if b"OK" in buf or b"ERROR" in buf:
                            break
                return b"OK" in buf and b"ERROR" not in buf
        except Exception:
            self.serial_connected = False
            return False

    # ------------------------------------------------------------------
    # Send API used by the escalation engine
    # ------------------------------------------------------------------
    def set_online(self, online: bool):
        """Simulate a dead zone (False) or restored connectivity (True)."""
        self.online = bool(online)

    def send_sms(self, recipient_phone: str, payload: str) -> dict:
        """Attempt to send one SMS. Never raises.

        Returns {"ok": bool, "actual_phone": str, "error": str|None, "mode": str}.
        TEST_MODE forces the destination to TEST_PHONE_NUMBER.
        """
        if self.test_mode:
            actual_phone = config.TEST_PHONE_NUMBER
            mode = "TEST_REDIRECT"
        else:
            actual_phone = recipient_phone
            mode = "SERIAL" if self.serial_connected else "SIMULATION"

        if not self.online:
            return {
                "ok": False,
                "actual_phone": actual_phone,
                "error": "no cellular signal (dead zone)",
                "mode": mode,
            }

        if self.test_mode:
            # Local mock transport: never touches the modem or a real number.
            ok = True
        elif self.serial_connected:
            ok = self._serial_send(actual_phone, payload)
            if not ok:
                return {
                    "ok": False,
                    "actual_phone": actual_phone,
                    "error": "modem send failed",
                    "mode": mode,
                }
        else:
            # No physical modem attached: local simulation transport.
            ok = True

        if ok:
            with self._log_lock:
                self.sent_log.append({
                    "to": actual_phone,
                    "original_recipient": recipient_phone,
                    "payload": payload,
                    "mode": mode,
                    "ok": True,
                })
                if len(self.sent_log) > 500:
                    del self.sent_log[:-500]
        return {"ok": ok, "actual_phone": actual_phone, "error": None, "mode": mode}

    # ------------------------------------------------------------------
    # Incoming UART listener (hardware mode only)
    # ------------------------------------------------------------------
    def start_serial_listener(self, on_sms):
        """Read incoming SMS lines from the SIMCom module in a daemon thread."""
        if self.test_mode or not self.serial_connected:
            return False
        self._stop_event.clear()

        def _loop():
            buf = ""
            while not self._stop_event.is_set():
                try:
                    data = self._serial.read(256) if self._serial else b""
                except Exception:
                    self.serial_connected = False
                    break
                if not data:
                    time.sleep(0.1)
                    continue
                buf += data.decode("utf-8", errors="replace")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    line = line.strip()
                    if line.startswith("THEERAM|"):
                        try:
                            on_sms(line, "SIM_UART")
                        except Exception as exc:
                            print(f"[serial] incoming SMS handler error: {exc}")

        self._listener_thread = threading.Thread(
            target=_loop, name="theeram-serial-listener", daemon=True
        )
        self._listener_thread.start()
        return True

    def stop(self):
        self._stop_event.set()
        if self._listener_thread is not None and self._listener_thread.is_alive():
            self._listener_thread.join(timeout=1.5)
        if not self.test_mode:
            self._close_serial()

    def status(self) -> dict:
        return {
            "test_mode": self.test_mode,
            "online": self.online,
            "serial_port": self.serial_port,
            "baud_rate": self.baud_rate,
            "serial_connected": self.serial_connected,
            "mode": "TEST_REDIRECT" if self.test_mode else (
                "SERIAL" if self.serial_connected else "SIMULATION"
            ),
        }
