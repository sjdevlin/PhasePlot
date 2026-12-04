from serial import Serial
from serial.serialutil import SerialException
from time import sleep, monotonic
from threading import RLock
from services import Logger, AppConfig

class AnnealerController():

    def __init__(self):
        
        #init does not need a serial number since only annealer can be conencted and 
        #it just queries the one picked up on the port specified by the config file
        #and then loads addresses and calibration based on the annealer's serial no.

        self._serial_lock = RLock()
        self._needs_resync = False
        self.logger = Logger() # Singleton instance
        my_app_config = AppConfig()  # Singleton instance - may be opened multiple times from different classes

        self.annealer_port = my_app_config.get("annealer_port")
        self.annealer_baudrate = my_app_config.get("annealer_baudrate")
        self.annealer_timeout = my_app_config.get("annealer_timeout")
        self.annealer_serial_delay = my_app_config.get("annealer_serial_delay")
        self.annealer_retries = my_app_config.get("annealer_retries")
        self.annealer_heat = my_app_config.get("annealer_heat")
        self.annealer_get_temp = my_app_config.get("annealer_get_temp")
        self.annealer_get_address = my_app_config.get("annealer_get_address")
        self.annealer_get_serial_number = my_app_config.get("annealer_get_serial_number")
        self.annealer_set_serial_number = my_app_config.get("annealer_set_serial_number")
        self.annealer_zero_all_wells = my_app_config.get("annealer_zero_all_wells")
        self.celsius_multiplier = my_app_config.get("celsius_multiplier")

    def connect(self):
        try:
            self.ser = Serial(self.annealer_port, self.annealer_baudrate, timeout=self.annealer_timeout)
            if self.ser.is_open:
                self.logger.info(f"Connected to plate.")
                self.ser.reset_input_buffer() # Clear input buffer
                return True
            else:
                return False
        except SerialException as e:
            self.logger.error(f"Error connecting to plate: {e}")
            self.ser = None
            return False

    def disconnect(self):
        """Close the serial port properly before closing the window."""
        if getattr(self, "ser", None) and self.ser.is_open:
            self.logger.info("Closing serial port")
            try:
                self.ser.close()
            except SerialException as e:
                self.logger.error(f"Error while closing serial port: {e}")
        

    def _send_command(self, command):
        if not getattr(self, "ser", None):
            raise SerialException("Serial connection not initialized")
        self.ser.write((command + '\n').encode())

    def _read_response(self):
        """Accept only complete lines; a timeout may also return a partial line."""
        raw = self.ser.readline()
        if not raw or not raw.endswith(b'\n'):
            return None
        return raw.decode(errors="replace").strip() or None

    def _resynchronise(self):
        """Drain late replies until quiet for one read timeout, with a bounded wait.

        This protocol has no request IDs. Silence reduces the chance of consuming
        an earlier reply, but cannot identify arbitrarily delayed responses.
        """
        original_timeout = self.ser.timeout
        quiet_period = max(float(self.annealer_timeout), float(self.annealer_serial_delay), 0.01)
        deadline = monotonic() + 3 * quiet_period
        try:
            self.ser.reset_input_buffer()
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise SerialException("Annealer did not become quiet during recovery")
                self.ser.timeout = min(quiet_period, remaining)
                discarded = self.ser.read(max(1, self.ser.in_waiting))
                if not discarded and remaining >= quiet_period:
                    self.ser.reset_input_buffer()
                    self._needs_resync = False
                    return
        finally:
            self.ser.timeout = original_timeout

    def _exchange(self, command, parse):
        """Serialise complete transactions and recover before retrying failures."""
        with self._serial_lock:
            for attempt in range(self.annealer_retries):
                try:
                    if not getattr(self, "ser", None) or not self.ser.is_open:
                        raise SerialException("Serial connection not initialized")
                    if self._needs_resync:
                        self._resynchronise()
                    # Discard any unsolicited data left between transactions.
                    self.ser.reset_input_buffer()
                    self._needs_resync = True
                    self._send_command(command)
                    sleep(self.annealer_serial_delay)
                    response = self._read_response()
                    if response is None:
                        raise ValueError("Timeout or incomplete response")
                    result = parse(response)
                    self.ser.reset_input_buffer()
                    self._needs_resync = False
                    return result
                except (SerialException, ValueError) as exc:
                    self._needs_resync = True
                    self.logger.warning(
                        f"Annealer command {command!r}, attempt {attempt + 1}: {exc}"
                    )
            # Keep the dirty flag even on exhaustion: the next command must
            # recover before writing, including when it is a different command.
            self.logger.error(f"Annealer command {command!r} failed after {self.annealer_retries} attempts")
            return None

    def _expect_echo(self, command, expected=None):
        def parse(response):
            if response != (command if expected is None else expected):
                raise ValueError(f"Unexpected response: {response!r}")
            return True
        return self._exchange(command, parse)

    def get_serial_number(self):
        result = self._exchange(self.annealer_get_serial_number, int)
        if result is not None:
            self.logger.info(f"Serial number returned: {result}")
        return result

    def set_serial_number(self, serial_number):
        command = f"{self.annealer_set_serial_number} {serial_number}"
        result = self._expect_echo(command, str(serial_number))
        if result:
            self.logger.info(f"Serial number {serial_number} saved to Plate")
        return result

    def get_sensors(self, num_wells):
        addresses = []

        def parse(response):
            nonlocal addresses
            addresses = [addr.strip() for addr in response.split('*') if addr.strip()]
            if len(addresses) != num_wells:
                raise ValueError(f"Found {len(addresses)} sensor addresses, expected {num_wells}")
            return addresses

        result = self._exchange(self.annealer_get_address, parse)
        if result is not None:
            self.addresses = result
            self.logger.info("Addresses found for all wells")
        # Preserve the existing return of the last partial list on failure.
        return addresses if result is None else result

    def get_temperature_celsius(self, sensor_address=None, calibration_factor=1.0):
        def parse(response):
            return (float(int(response)) + calibration_factor) * self.celsius_multiplier
        return self._exchange(f"{self.annealer_get_temp} {sensor_address}", parse)

    def apply_heat(self, index=None, intensity=0):
        return self._expect_echo(f"{self.annealer_heat} {index} {intensity}")

    def zero_all_wells(self):
        result = self._expect_echo(self.annealer_zero_all_wells)
        if result:
            self.logger.info("Switched off all wells")
        return result
