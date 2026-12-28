"""CM5/Pi camera video plans, shared by capture and controls.

Validated on this Pi: explicit 1640x1232 and 3280x2464 sensor modes both
report ScalerCrop (0,0)/3280x2464. Automatic VGA is a centre crop.
FPS limits are validated sensor targets, NOT promised MJPEG delivery rates.
Wide presets fit the approximately 4:3 OV5647/IMX219 sensors into the requested
size without cropping. IMX415 uses its reported native 16:9 sensor mode rather
than asking libcamera to guess a mode from the older 4:3 preset catalog.
The browser supplies side bars; no software JPEG re-encode is performed.
"""

import math

VIDEO_MODES = [
    dict(width=w, height=h, outputWidth=ow, outputHeight=oh, maxFps=fps,
         sensorMode=sensor, label=label, fullScene=True)
    for w,h,ow,oh,fps,sensor,label in (
        (640,480,640,480,60,'1640:1232:10','VGA · 640 × 480 · full scene'),
        (1280,720,960,720,60,'1640:1232:10','720 high · 960 × 720 · full scene'),
        (1640,1232,1640,1232,30,'1640:1232:10','2 MP · 1640 × 1232 · full scene'),
        (1920,1080,1440,1080,30,'1640:1232:10','1080 high · 1440 × 1080 · full scene'),
        (3280,2464,3280,2464,15,'3280:2464:10','8 MP · 3280 × 2464 · full scene'),
    )
]

def mode_for(width, height):
    return next((m for m in VIDEO_MODES if (m['width'],m['height']) == (width,height)), None)

def video_modes(info=None):
    """Camera-specific outputs; never reuse a 4:3 sensor preset on IMX415."""
    if not info or info.get('backend') != 'libcamera' or str(info.get('model', '')).lower() != 'imx415':
        return VIDEO_MODES
    modes = [m for m in info.get('modes', []) if m.get('width', 0) > 0 and m.get('height', 0) > 0]
    sensor = max(modes, key=lambda m: m['width'] * m['height'], default={'width':3864,'height':2192})
    width, height = sensor['width'], sensor['height']
    rates = [float(m.get('fps') or 0) for m in modes if (m['width'], m['height']) == (width, height)]
    # Do not floor fractional mode rates or impose an application FPS ceiling.
    # A smaller output still reads this full sensor mode; it cannot invent a
    # 60 FPS readout when the installed driver advertises only 30 FPS.
    maximum = max((rate for rate in rates if math.isfinite(rate) and rate > 0), default=30)
    output = []
    for old in VIDEO_MODES:
        w, h = old['width'], old['height']
        if (w, h) == (3280, 2464):
            ow, oh = width, height
            label = f'8.3 MP native · {ow} × {oh} · full sensor'
        elif (w, h) in ((640, 480), (1640, 1232)):
            ow, oh = w, round(w * height / width / 2) * 2
            label = f'{ow} × {oh} · native aspect · full scene'
        else:
            ow, oh = w, h
            label = f'{ow} × {oh} · full scene'
        output.append(dict(old, outputWidth=ow, outputHeight=oh, maxFps=maximum,
                           sensorMode=f'{width}:{height}:10', sensorWidth=width,
                           sensorHeight=height, fpsSource='sensor-mode', label=label, fullScene=True))
    return output


def video_settings(raw, info=None):
    """Missing FPS defaults to the active mode maximum; saved lower FPS stays."""
    modes = video_modes(info)
    mode = next((m for m in modes if (m['width'],m['height']) == (raw.get('width',1280),raw.get('height',720))), modes[1])
    fps = raw.get('preview_fps',mode['maxFps'])
    if type(fps) not in (int,float) or not math.isfinite(fps): fps = mode['maxFps']
    return dict(width=mode['width'],height=mode['height'],
                preview_fps=max(1,min(fps,mode['maxFps'])),
                jpeg_quality=raw.get('jpeg_quality',85),sharpening=raw.get('sharpening',1))

def plan_for(info, settings):
    """Choose a native full-FOV mode for known CSI sensors; leave other paths intact."""
    plan = dict(width=settings['width'],height=settings['height'],
                targetFps=settings['preview_fps'],fullScene=False,sensorMode=None)
    model = str(info.get('model','')).lower()
    if info.get('backend') == 'libcamera' and model == 'imx415':
        # IMX415 reports a 3864x2192 (10-bit) native sensor mode. The shared
        # legacy presets are mostly 4:3; without pinning the sensor mode,
        # libcamera may silently pick a crop-oriented mode. Select the largest
        # mode actually reported by the camera catalog and request its complete
        # sensor area. Keep the user's chosen output dimensions and cap FPS at
        # the rate reported for that native mode (30 fps on the installed
        # Arducam module/runtime).
        modes = [item for item in info.get('modes', [])
                 if type(item.get('width')) is int and type(item.get('height')) is int
                 and item['width'] > 0 and item['height'] > 0]
        sensor = max(modes, key=lambda item: item['width'] * item['height'],
                     default={'width': 3864, 'height': 2192, 'fps': 30.0})
        sensor_width, sensor_height = sensor['width'], sensor['height']
        reported_rates = [float(item.get('fps', 0) or 0) for item in modes
                          if item['width'] == sensor_width and item['height'] == sensor_height
                          and math.isfinite(float(item.get('fps', 0) or 0))
                          and float(item.get('fps', 0) or 0) > 0]
        max_fps = max(reported_rates, default=30.0)
        output = next((m for m in video_modes(info) if (m['width'],m['height']) == (settings['width'],settings['height'])), None)
        output_width, output_height = (output['outputWidth'],output['outputHeight']) if output else (settings['width'],settings['height'])
        output_ratio = output_width / output_height
        sensor_ratio = sensor_width / sensor_height
        plan.update(
            width=output_width, height=output_height,
            targetFps=min(settings['preview_fps'], max_fps),
            sensorMode=f'{sensor_width}:{sensor_height}:10',
            fullScene=abs(output_ratio / sensor_ratio - 1) < 0.03,
            maxTargetFps=max_fps,
        )
        return plan
    if info.get('backend') == 'libcamera' and model in ('imx219', 'ov5647'):
        mode = mode_for(settings['width'],settings['height'])
        if mode:
            sensor_mode = mode['sensorMode']
            max_fps = mode['maxFps']
            target_fps = settings['preview_fps']
            if model == 'ov5647':
                # OV5647 does not have IMX219's 1640x1232 / 3280x2464 modes.
                # Asking for those makes libcamera choose its closest mode; at
                # 1080p that can be the cropped 1920x1080 sensor mode. Pin the
                # sensor to its 4:3 full-FOV binned mode for every smaller output,
                # and to its native full-resolution 4:3 mode for the largest one.
                largest = (settings['width'],settings['height']) == (3280,2464)
                sensor_mode = '2592:1944:10' if largest else '1296:972:10'
                sensor_fps = 15 if largest else 42
                max_fps = min(max_fps,sensor_fps)
                target_fps = min(target_fps,max_fps)
            plan.update(width=mode['outputWidth'],height=mode['outputHeight'],
                        targetFps=target_fps,sensorMode=sensor_mode,
                        fullScene=True,maxTargetFps=max_fps)
    return plan


def startup_failure_message(info, reason, diagnostic=''):
    """Turn a camera startup timeout into a concise, model-aware diagnosis."""
    model = str((info or {}).get('model', '')).lower()
    lines = [line.strip() for line in str(diagnostic).splitlines() if line.strip()]
    details = ' '.join(str(diagnostic).split())[-360:]
    if model == 'imx415' and (
            'camera frontend has timed out' in details.lower()
            or 'did not produce a frame' in reason.lower()):
        key_line = next((line for line in reversed(lines)
                         if any(marker in line.lower() for marker in (
                             'camera frontend has timed out', 'device timeout detected',
                             'sensor connector is attached securely',
                         ))), '')
        # Keep the key action at the start: the caller deliberately bounds
        # status text, so a long libcamera report must not truncate the fix.
        message = ('IMX415 CSI timeout: check CAM1 ribbon seating/orientation '
                   'and the Waveshare MIPI1 jumper.')
        if key_line:
            message += f' [{key_line}]'
        return message[:180]
    return f'{reason}: {details}' if details else reason

def select_target(previous, updated, body, info=None):
    """Resolution change means max target unless the user explicitly moved FPS."""
    mode = next((m for m in video_modes(info) if (m['width'],m['height']) == (updated['width'],updated['height'])), None)
    changed = (updated['width'],updated['height']) != (previous['width'],previous['height'])
    if mode and (body.get('fps_max') is True or changed and body.get('fps_manual') is not True):
        updated['preview_fps'] = mode['maxFps']
    return updated
