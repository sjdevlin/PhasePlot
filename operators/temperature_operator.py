from contextlib import nullcontext
from datetime import datetime
import math
from threading import Event
from time import sleep, monotonic

from hardware import AnnealerController, PeltierController
from models import ResultRunData
from services import Logger, AppConfig, PIDCalculator


class RunStopped(Exception):
    pass


class TemperatureOperator:
    def __init__(
        self,
        temperature_profile,
        result_run,
        db,
        time_at_temperature,
        actual_temperature,
        target_temperature,
        temperature_last_update,
        shared_lock,
        stop_event=None,
        error_callback=None,
    ):
        self.db = db
        self.logger = Logger()
        self.app_config = AppConfig()
        self.result_run = result_run
        self.temperature_profile = temperature_profile

        self.time_at_temperature = time_at_temperature
        self.actual_temperature = actual_temperature
        self.target_temperature = target_temperature
        self.temperature_last_update = temperature_last_update
        self.shared_lock = shared_lock
        self.stop_event = stop_event
        self.error_callback = error_callback

        self.result_set = self.db.get_result_set_by_id(self.result_run.result_set_id)
        self.experiment = self.db.get_experiment_by_id(self.result_run.experiment_id)

        self.annealer_controller = AnnealerController()
        self.peltier_controller = None
        self.peltier_offset = 0.0
        self.last_peltier_target = None
        self.plate_ready = None

        if bool(self.app_config.get("Peltier_present", False)):
            self.peltier_controller = PeltierController()
            self.plate_ready = Event()
            self.peltier_offset = float(self.app_config.get("Peltier_offset", 0.0))

        if not self.annealer_controller.connect():
            raise RuntimeError("Failed to connect to annealer; aborting temperature operator setup")

        self.logger.info("Annealer connected")
        serial_number = self.annealer_controller.get_serial_number()
        self.annealer_parameters = self.db.get_annealer_by_serial_number(serial_number)
        if not self.annealer_parameters:
            raise RuntimeError(f"Annealer serial {serial_number} not found in database")

        self.result_run.annealer_id = self.annealer_parameters.id
        self.sample_wells = self._active_sample_wells()

    def _active_sample_wells(self):
        wells = {(well.well_row, well.well_column): well for well in self.annealer_parameters.wells}
        active = []
        for sample in self.experiment.sample:
            position = (sample.well_row, sample.well_column)
            well = wells.get(position)
            label = f"{position[0]}{position[1]}"
            if well is None:
                raise RuntimeError(f"No annealer mapping found for well {label}")
            if not well.active:
                continue
            if not well.sensor_address:
                raise RuntimeError(f"No sensor address for active well {label}")
            active.append((sample, well))
        if not active:
            raise RuntimeError("No active experiment wells for temperature control")
        return active

    def request_stop(self, reason="Temperature control stop requested"):
        self.logger.warning(reason)
        if self.stop_event is not None:
            self.stop_event.set()

    def run(self):
        try:
            self._run_control_loop()
        except RunStopped:
            if self.result_run.status in {"Running", "Paused"}:
                self.result_run.status = "Aborted"
            self.logger.warning("Temperature control stopped.")

        except Exception as exc:
            self.result_run.status = "Failed"
            self.logger.error(f"Temperature run failed: {exc}")
            self._notify_error("temperature", exc)

        finally:
            try:
                if not self.annealer_controller.zero_all_wells():
                    raise RuntimeError("Annealer did not acknowledge heater shutdown")
                self.logger.info("All wells set to zero heat")
            except Exception as exc:
                self.logger.error(f"Failed to zero annealer wells: {exc}")

            if self.peltier_controller is not None:
                try:
                    self.peltier_controller.set_status("inactive")
                    self.logger.info("Peltier disabled.")
                except Exception as exc:
                    self.logger.error(f"Failed to disable Peltier: {exc}")

            try:
                self.db.update_result_run(self.result_run)
            except Exception as exc:
                self.logger.error(f"Failed to persist temperature run status: {exc}")

            self.logger.info(
                f"Temperature thread exited with status: {self.result_run.status}"
            )

    def _run_control_loop(self):
        max_intensity = int(self.app_config.get("max_heat_intensity"))
        tolerance_c = float(self.app_config.get("temperature_target_tolerance", 0.2))
        tolerance_hysteresis_c = float(self.app_config.get("temperature_target_hysteresis", 0.1))
        reset_grace_s = float(self.app_config.get("temperature_target_reset_grace_seconds", 5.0))
        loop_period_s = float(self.app_config.get("temperature_poll_interval_seconds", 1.0))

        self.logger.info(
            f"Started temperature run for experiment {self.experiment.id} with result set {self.result_set.id}"
        )

        pid_calculators = {}
        time_target_temperature_reached = {}
        out_of_band_started = {}
        last_target_temperature = {}
        last_update_time = {}

        for sample, _ in self.sample_wells:
            pid_calculators[sample.id] = PIDCalculator(
                self.result_run.pid_kp,
                self.result_run.pid_ki,
                self.result_run.pid_kd,
            )
            now_dt = datetime.now()
            last_update_time[sample.id] = now_dt
            time_target_temperature_reached[sample.id] = None
            out_of_band_started[sample.id] = None

        peltier = self.peltier_controller is not None
        if peltier:
            max_intensity = min(max_intensity, int(self.app_config.get("Peltier_max_heat_intensity", max_intensity)))
            if max_intensity < 0 or not math.isfinite(self.peltier_offset) or self.peltier_offset >= 0:
                raise ValueError("Peltier runs require a nonnegative heater cap and a negative plate offset")
            self._precondition_plate(loop_period_s)
            with self.shared_lock or nullcontext():
                for sample, _ in self.sample_wells:
                    self.time_at_temperature[sample.id] = -1
                    last_update_time[sample.id] = datetime.now()
            self.plate_ready.set()

        shared_soak_started = None
        shared_soak_target = None
        terminal_statuses = {"Complete", "Failed", "Aborted"}
        active_statuses = {"Running", "Paused"}

        while True:
            self._raise_if_stopped()
            current_status = self.result_run.status
            if current_status in terminal_statuses:
                break
            if current_status not in active_statuses:
                sleep(loop_period_s)
                continue

            cycle_started = datetime.now()
            result_rows = []
            with self.shared_lock or nullcontext():
                cycle_targets = {sample.id: self.target_temperature[sample.id] for sample, _ in self.sample_wells}
            lowest_target_temperature = min(cycle_targets.values())
            cycle_readings = {}

            if (
                self.peltier_controller is not None
                and (
                    self.last_peltier_target is None
                    or abs(lowest_target_temperature - self.last_peltier_target) > 1e-9
                )
            ):
                peltier_target = lowest_target_temperature + self.peltier_offset
                self.peltier_controller.set_temperature(peltier_target)
                self.last_peltier_target = lowest_target_temperature
                self.logger.info(
                    f"Peltier target set to {peltier_target:.2f} C "
                    f"(lowest well target {lowest_target_temperature:.2f} C)."
                )

            for sample, annealer_well in self.sample_wells:
                self._raise_if_stopped()
                well_row = sample.well_row
                well_column = sample.well_column

                sensor_address = annealer_well.sensor_address
                if not sensor_address:
                    raise RuntimeError(
                        f"No sensor address for sample {sample.id} in well {well_row}{well_column}"
                    )

                calibration_offset = annealer_well.calibration_factor
                heater_index = annealer_well.well_index

                current_time = datetime.now()
                dt = max((current_time - last_update_time[sample.id]).total_seconds(), 1e-3)
                last_update_time[sample.id] = current_time

                current_temp = self.annealer_controller.get_temperature_celsius(
                    sensor_address=sensor_address,
                    calibration_factor=calibration_offset,
                )

                if peltier:
                    last_reading = self.temperature_last_update.get(sample.id)
                    stall_timeout = float(self.app_config.get("temperature_stall_timeout_seconds", 60))
                    if last_reading is not None and monotonic() - last_reading >= stall_timeout:
                        raise RuntimeError(f"Well {well_row}{well_column} temperature updates went stale")
                    if cycle_targets != shared_soak_target:
                        pid_calculators[sample.id].reset()
                    self._check_temperature(current_temp, cycle_targets[sample.id], f"{well_row}{well_column}")
                    cycle_readings[sample.id] = (current_temp, monotonic())
                if current_temp is None:
                    self.logger.error(
                        f"Failed to read temperature for sample {sample.id} at well {well_row}{well_column}"
                    )
                    continue

                target_temp = cycle_targets[sample.id]
                error = target_temp - current_temp
                if not peltier:
                    sample_update_mono = monotonic()
                    if self.shared_lock is None:
                        self.actual_temperature[sample.id] = current_temp
                        self.temperature_last_update[sample.id] = sample_update_mono
                        target_temp = self.target_temperature[sample.id]
                    else:
                        with self.shared_lock:
                            self.actual_temperature[sample.id] = current_temp
                            self.temperature_last_update[sample.id] = sample_update_mono
                            target_temp = self.target_temperature[sample.id]

                    previous_target = last_target_temperature.get(sample.id)
                    if previous_target is None or abs(target_temp - previous_target) > 1e-9:
                        time_target_temperature_reached[sample.id] = None
                        out_of_band_started[sample.id] = None
                        if self.shared_lock is None:
                            self.time_at_temperature[sample.id] = 0
                        else:
                            with self.shared_lock:
                                self.time_at_temperature[sample.id] = 0
                    last_target_temperature[sample.id] = target_temp

                    error = target_temp - current_temp
                    abs_error = abs(error)
                    now_mono = monotonic()
                    enter_band_tol = tolerance_c
                    exit_band_tol = tolerance_c + max(0.0, tolerance_hysteresis_c)
                    start_time = time_target_temperature_reached[sample.id]
                    out_since = out_of_band_started[sample.id]

                    if start_time is None:
                        if abs_error <= enter_band_tol:
                            time_target_temperature_reached[sample.id] = now_mono
                            out_of_band_started[sample.id] = None
                            seconds_at_target = 0
                        else:
                            seconds_at_target = 0
                    else:
                        if abs_error <= exit_band_tol:
                            if out_since is not None:
                                # Exclude brief out-of-band excursions from soak timing.
                                time_target_temperature_reached[sample.id] += max(0.0, now_mono - out_since)
                                out_of_band_started[sample.id] = None
                                start_time = time_target_temperature_reached[sample.id]
                            seconds_at_target = int(max(0.0, now_mono - start_time))
                        else:
                            if out_since is None:
                                out_of_band_started[sample.id] = now_mono
                                out_since = now_mono
                            if now_mono - out_since >= reset_grace_s:
                                time_target_temperature_reached[sample.id] = None
                                out_of_band_started[sample.id] = None
                                seconds_at_target = 0
                                self.logger.warning(
                                    f"Soak timer reset for sample {sample.id}: "
                                    f"out of tolerance for {reset_grace_s:.1f}s "
                                    f"(target {target_temp:.2f} C, actual {current_temp:.2f} C)."
                                )
                            else:
                                # Hold timer during short excursions; only sustained drift resets.
                                seconds_at_target = int(max(0.0, out_since - start_time))

                    if self.shared_lock is None:
                        self.time_at_temperature[sample.id] = seconds_at_target
                    else:
                        with self.shared_lock:
                            self.time_at_temperature[sample.id] = seconds_at_target

                if peltier:
                    pid_output, _, _, _ = pid_calculators[sample.id].update(
                        error, dt, output_limits=(0, max_intensity)
                    )
                    intensity = int(pid_output)
                elif error > 1.0:
                    intensity = max_intensity
                    pid_calculators[sample.id].reset()
                elif error < -1.0:
                    intensity = 0
                    pid_calculators[sample.id].reset()
                else:
                    pid_output, _, _, _ = pid_calculators[sample.id].update(
                        error, dt, output_limits=(0, max_intensity)
                    )
                    intensity = max(0, min(int(pid_output), max_intensity))

                if not self.annealer_controller.apply_heat(index=heater_index, intensity=intensity) and peltier:
                    raise RuntimeError(f"Well {well_row}{well_column} heater command was not acknowledged")

                elapsed_seconds = int((current_time - self.result_run.start_date_time).total_seconds())
                elapsed_minutes = int(elapsed_seconds / 60)

                result_rows.append(
                    ResultRunData(
                        sample_id=sample.id,
                        result_run_id=self.result_run.id,
                        reading_date_time=current_time,
                        target_temperature=target_temp,
                        elapsed_minutes=elapsed_minutes,
                        actual_temperature=current_temp,
                        heat_applied=intensity,
                    )
                )

            if peltier:
                now = monotonic()
                stall_timeout = float(self.app_config.get("temperature_stall_timeout_seconds", 60))
                if any(now - timestamp >= stall_timeout for _, timestamp in cycle_readings.values()):
                    raise RuntimeError("Well temperature readings went stale during the control sweep")
                with self.shared_lock or nullcontext():
                    if all(self.target_temperature[sample_id] == target for sample_id, target in cycle_targets.items()):
                        all_in_band = all(
                            abs(value - cycle_targets[sample_id]) <= tolerance_c
                            for sample_id, (value, _) in cycle_readings.items()
                        )
                        if not all_in_band or cycle_targets != shared_soak_target:
                            shared_soak_started = None
                        if all_in_band and shared_soak_started is None:
                            shared_soak_started = now
                        shared_soak_target = cycle_targets
                        seconds = -1 if shared_soak_started is None else int(now - shared_soak_started)
                        for sample_id, (value, timestamp) in cycle_readings.items():
                            self.actual_temperature[sample_id] = value
                            self.temperature_last_update[sample_id] = timestamp
                            self.time_at_temperature[sample_id] = seconds

            self.db.add_result_run_data_batch(result_rows)

            elapsed = (datetime.now() - cycle_started).total_seconds()
            sleep(max(0.0, loop_period_s - elapsed))


    def _stop_requested(self):
        return self.stop_event is not None and self.stop_event.is_set()

    def _raise_if_stopped(self):
        if self._stop_requested():
            self.logger.warning("Temperature control stop event detected.")
            raise RunStopped()

    def _check_temperature(self, temperature, target, well):
        if temperature is None or not math.isfinite(temperature):
            raise RuntimeError(f"Missing or invalid temperature for well {well}")
        margin = float(self.app_config.get("Peltier_overtemperature_margin_c", 3.0))
        if not math.isfinite(margin) or margin <= 0:
            raise ValueError("Peltier_overtemperature_margin_c must be positive and finite")
        limit = target + margin
        absolute_limit = self.app_config.get("Peltier_max_well_temperature_c")
        if absolute_limit is not None:
            absolute_limit = float(absolute_limit)
            if not math.isfinite(absolute_limit):
                raise ValueError("Peltier_max_well_temperature_c must be finite")
            limit = min(limit, absolute_limit)
        if temperature > limit:
            raise RuntimeError(f"Well {well} over-temperature: {temperature:.2f} C (limit {limit:.2f} C)")

    def _precondition_plate(self, loop_period):
        start = float(self.temperature_profile.start_temp)
        soak = 60 * float(self.app_config.get("Peltier_initial_soak_minutes", 5))
        settle = 60 * float(self.app_config.get("Peltier_initial_settle_minutes", soak / 60))
        timeout = 60 * float(self.app_config.get("Peltier_initial_timeout_minutes", 30))
        stale = float(self.app_config.get("temperature_stall_timeout_seconds", 60))
        if not all(math.isfinite(v) for v in (start, soak, settle, timeout, stale)) or not (
            soak > 0 and settle >= 0 and timeout > settle + soak and stale > 0
        ):
            raise ValueError("Invalid Peltier preconditioning times or starting temperature")
        if not self.annealer_controller.zero_all_wells():
            raise RuntimeError("Annealer did not acknowledge switching all well heaters off")

        plate_target = start + self.peltier_offset
        self.peltier_controller.set_temperature(plate_target)
        self.peltier_controller.set_status("active")
        self.last_peltier_target = start
        self.logger.info(f"Peltier preconditioning started at plate setpoint {plate_target:.2f} C")
        started = monotonic()
        qualified_since = None
        previous_sweep = started
        while True:
            readings = []
            sweep_started = monotonic()
            for sample, well in self.sample_wells:
                self._raise_if_stopped()
                value = self.annealer_controller.get_temperature_celsius(
                    sensor_address=well.sensor_address, calibration_factor=well.calibration_factor,
                )
                label = f"{sample.well_row}{sample.well_column}"
                cutoff_target = max(start, float(self.temperature_profile.end_temp))
                self._check_temperature(value, cutoff_target, label)
                readings.append((label, value))

            now = monotonic()
            if now - previous_sweep >= stale or now - sweep_started >= stale:
                raise RuntimeError("Well temperatures went stale during Peltier preconditioning")
            previous_sweep = now
            if now - started >= timeout:
                hottest_well, hottest_temp = max(readings, key=lambda reading: reading[1])
                raise RuntimeError(
                    f"Peltier preconditioning timed out after {timeout / 60:g} minutes "
                    f"before completing the soak at or below {start:.2f} C. "
                    f"Hottest well {hottest_well}: {hottest_temp:.2f} C."
                )
            if now - started >= settle:
                if all(value <= start for _, value in readings):
                    if qualified_since is None:
                        qualified_since = now
                    if now - qualified_since >= soak:
                        self.logger.info("Peltier preconditioning complete. Enabling well heating.")
                        return
                else:
                    qualified_since = None
            sleep(max(0.0, loop_period - (now - sweep_started)))

    def _notify_error(self, source, exc):
        if self.stop_event is not None:
            self.stop_event.set()
        if callable(self.error_callback):
            try:
                self.error_callback(source, str(exc))
            except Exception:
                pass
