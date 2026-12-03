"""Hardware-independent decisions for bounded stack quality correction."""
import math


def focus_coverage(scores, prominence=0.1):
    """Return covered, towards_first, towards_last, or uncertain."""
    if len(scores) < 3 or not all(math.isfinite(s) for s in scores):
        return "uncertain"
    curve = list(scores)
    if len(curve) >= 5:
        curve[1:-1] = [
            (scores[i - 1] + 2 * scores[i] + scores[i + 1]) / 4
            for i in range(1, len(scores) - 1)
        ]
    peak = max(curve)
    if peak <= 0:
        return "uncertain"
    left_drop = (peak - curve[0]) / peak
    right_drop = (peak - curve[-1]) / peak
    if left_drop >= prominence and right_drop >= prominence:
        return "covered"
    if left_drop >= prominence and right_drop < prominence:
        return "towards_last"
    if right_drop >= prominence and left_drop < prominence:
        return "towards_first"
    return "uncertain"


def assess_stack(frames, channels, exposure, gain, step, config):
    """Suggest one correction; each suggestion must be checked by recapture.

    Exposure/gain are shared across channels. Opposing focus directions are
    ambiguous and never result in a guessed motion.
    """
    target = float(config.get("stack_intensity_target", 0.75))
    saturation_limit = float(config.get("stack_saturation_fraction", 0.001))
    minimum = float(config.get("minimum_exposure_time", 100))
    maximum = float(config.get("maxmimum_exposure_time", exposure))
    if channels < 1 or not frames or len(frames) % channels:
        raise ValueError("A stack must contain complete, nonempty channel groups")
    if not all(math.isfinite(v) for v in (minimum, maximum, exposure, gain)):
        raise ValueError("Exposure and gain limits/settings must be finite")
    if not 0 < target < 1 or not 0 < saturation_limit <= 1:
        raise ValueError("Invalid stack intensity/saturation thresholds")
    if not 0 < minimum <= maximum or not minimum <= exposure <= maximum:
        raise ValueError("Exposure must be within configured minimum and maximum")
    if not 0 <= gain <= 29.9:
        raise ValueError("Gain must be between 0 and 29.9 dB")
    groups = [frames[i::channels] for i in range(channels)]
    peaks = [max(f["maximum_intensity"] / f["intensity_limit"] for f in group) for group in groups]
    focus = [focus_coverage([f["focus_score"] for f in group],
                            float(config.get("stack_focus_prominence", 0.1))) for group in groups]
    # Use measured positions when available, including their physical direction.
    if len(groups[0]) > 1 and all("z_um" in f for f in groups[0]):
        positions = [f["z_um"] for f in groups[0]]
        differences = [b - a for a, b in zip(positions, positions[1:])]
        if all(d > 0 for d in differences) or all(d < 0 for d in differences):
            step = (positions[-1] - positions[0]) / (len(positions) - 1)
        else:
            focus = ["uncertain"] * channels
            step = 0
    result = dict(exposure=exposure, gain=gain, shift=0.0, accepted=False,
                  focus=focus, channel_peak_fractions=peaks, action="none")
    if any(f["saturated_fraction"] >= saturation_limit for f in frames):
        result["reason"] = "saturated"
        if exposure > minimum:
            result.update(exposure=max(minimum, exposure * 0.5), action="exposure")
        elif gain > 0:
            result.update(gain=max(0.0, gain - 3.0), action="gain")
        return result
    directions = set(focus) - {"covered"}
    if step and directions in ({"towards_first"}, {"towards_last"}):
        span = (len(groups[0]) - 1) * step
        result.update(shift=span * (0.5 if "towards_last" in directions else -0.5),
                      action="focus", reason="focus_outside_stack")
        return result
    if min(peaks) < target:
        result["reason"] = "underexposed"
        factor = min(2.0, target / max(min(peaks), 1e-9))
        if exposure < maximum:
            result.update(exposure=min(maximum, exposure * factor), action="exposure")
        elif gain < 29.9:
            result.update(gain=min(29.9, gain + 3.0), action="gain")
        return result
    result["accepted"] = all(f == "covered" for f in focus)
    result["reason"] = "accepted" if result["accepted"] else "focus_uncertain"
    return result
