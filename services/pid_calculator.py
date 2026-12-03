class PIDCalculator:
    def __init__(self, kp, ki, kd):
        self.kp = kp
        self.ki = ki
        self.kd = kd
        self.integral = 0.0
        self.last_error = 0.0

    def update(self, error, dt, output_limits=None):
        derivative = (error - self.last_error) / dt if dt > 0 else 0.0
        self.last_error = error
        candidate_integral = self.integral + error * dt
        candidate_output = self.kp * error + self.ki * candidate_integral + self.kd * derivative
        integral_change = self.ki * (candidate_integral - self.integral)
        if output_limits is None or not (
            (candidate_output > output_limits[1] and integral_change > 0)
            or (candidate_output < output_limits[0] and integral_change < 0)
        ):
            self.integral = candidate_integral
        pid_output = self.kp * error + self.ki * self.integral + self.kd * derivative
        if output_limits is not None:
            pid_output = max(output_limits[0], min(pid_output, output_limits[1]))
        return pid_output, (self.kp*error), (self.integral*self.ki), (self.kd * derivative)
    
    def reset(self):
        self.integral = 0.0
        self.last_error = 0.0
