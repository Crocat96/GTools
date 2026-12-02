"""DLSS Render: a fast alternative render through the Cycles viewport with NVIDIA DLSS.

Blender 5.3 only offers DLSS (Ray Reconstruction + upscaling) for the viewport: the
final-render denoiser does not accept it. So this captures the viewport instead:

  1. A 3D View is set to the camera, Rendered shading, Cycles DLSS denoiser, overlays,
     gizmos and side regions off. The camera is zoomed 1:1 (one screen pixel per output
     pixel) when the frame fits in the area; otherwise it is fitted and the output is
     smaller than the render resolution.
  2. For every frame: `frame_set`, then the area is grabbed (`screen.screenshot_area`) until
     the camera frame stops changing (the viewport finished its samples) or the time limit
     passes, and it is saved as PNG. A POST_PIXEL draw handler can't be used: it only sees the
     overlay layer, the Cycles picture is composited afterwards. The modal operator eats all
     events but Esc, so no menu or tooltip opens on top while it runs.
  3. Animations can be turned into an MP4 through a temporary scene's sequencer, and the
     frames can be stacked as layers of a PSD in Photoshop (first frame at the bottom).

Everything changed in the view and the scene is restored at the end or on Esc. What you
get is what the viewport shows (display transform applied, no compositor, no motion blur).
"""

import os
import subprocess
import tempfile
import time

import bpy
import numpy as np
from bpy.props import BoolProperty, FloatProperty, PointerProperty, StringProperty
from bpy_extras import view3d_utils

from .photoshop_bridge import find_photoshop, write_jsx

ADDON_ID = __package__


class GTOOLS_DLSSSettings(bpy.types.PropertyGroup):
    output_dir: StringProperty(
        name="Folder",
        description="Where the frames are saved (a subfolder is made for every render). "
                    "Relative paths need a saved .blend; otherwise the temp folder is used",
        default="//DLSS/", subtype='DIR_PATH',
    )
    max_wait: FloatProperty(
        name="Max Wait",
        description="Longest time to wait for a frame to finish its viewport samples, in seconds",
        default=20.0, min=1.0, max=600.0, unit='TIME_ABSOLUTE',
    )
    make_movie: BoolProperty(
        name="Make MP4", description="Also join the animation frames into an H.264 MP4", default=True)
    open_photoshop: BoolProperty(
        name="Open in Photoshop",
        description="Stack the frames as layers of one document in Photoshop, first frame at the bottom "
                    "and the last on top, and save a PSD next to the PNGs",
        default=False)


def _settings(context):
    return context.scene.gtools_dlss


def dlss_problem(context):
    """Why DLSS can't run, or None."""
    scene = context.scene
    if scene.render.engine != 'CYCLES':
        return "Needs the Cycles render engine"
    if scene.camera is None:
        return "The scene has no active camera"
    addon = context.preferences.addons.get("cycles")
    prefs = addon.preferences if addon else None
    if prefs is None or not hasattr(prefs, "has_dlss_gpu_devices"):
        return "This Blender has no DLSS"
    try:
        ok = prefs.has_dlss_gpu_devices()
    except Exception:
        ok = False
    if not ok:
        return "No DLSS GPU enabled (Preferences > System > OptiX / CUDA, RTX card)"
    return None


def _view3d(context):
    """(window, area, region, space) of the 3D View to use: the current one, else the biggest."""
    win = context.window
    if context.area and context.area.type == 'VIEW_3D':
        area = context.area
    else:
        areas = [a for a in win.screen.areas if a.type == 'VIEW_3D']
        if not areas:
            return None
        area = max(areas, key=lambda a: a.width * a.height)
    region = next((r for r in area.regions if r.type == 'WINDOW'), None)
    return win, area, region, area.spaces.active


def _snapshot(obj, names):
    return [(obj, n, getattr(obj, n)) for n in names if hasattr(obj, n)]


def _restore(snap):
    for obj, name, value in snap:
        try:
            setattr(obj, name, value.copy() if hasattr(value, "copy") else value)
        except Exception:
            pass


def _camera_rect(scene, region, rv3d):
    """Camera frame in region pixels: (x0, y0, x1, y1), y up."""
    cam = scene.camera
    pts = []
    for co in cam.data.view_frame(scene=scene):
        p = view3d_utils.location_3d_to_region_2d(region, rv3d, cam.matrix_world @ co)
        if p is None:
            return None
        pts.append(p)
    xs = [p.x for p in pts]
    ys = [p.y for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _read_png(path):
    import OpenImageIO as oiio
    inp = oiio.ImageInput.open(path)
    if inp is None:
        return None
    spec = inp.spec()
    data = inp.read_image(0, 0, 0, min(spec.nchannels, 3), oiio.UINT8)
    inp.close()
    return np.asarray(data, dtype=np.uint8).reshape(spec.height, spec.width, -1)


def _write_png(path, rgb):
    import OpenImageIO as oiio
    h, w = rgb.shape[:2]
    out = oiio.ImageOutput.create(path)
    if out is None or not out.open(path, oiio.ImageSpec(w, h, 3, oiio.UINT8)):
        raise RuntimeError("Could not write " + path)
    out.write_image(np.ascontiguousarray(rgb[:, :, :3]))
    out.close()


def _safe(name):
    keep = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
    return keep.strip("_") or "untitled"


def _export_folder(context, settings, animation):
    base = settings.output_dir or "//DLSS/"
    if base.startswith("//") and not bpy.data.filepath:
        base = os.path.join(tempfile.gettempdir(), "GTools_DLSS")
    base = bpy.path.abspath(base)
    blend = bpy.path.display_name_from_filepath(bpy.data.filepath) or "untitled"
    kind = "anim" if animation else "still"
    folder = os.path.join(base, "%s_%s_%s_%s" % (_safe(blend), _safe(context.scene.camera.name), kind,
                                                  time.strftime("%Y%m%d_%H%M%S")))
    os.makedirs(folder, exist_ok=True)
    return folder


def encode_mp4(frames, movie_path, fps, fps_base):
    """Join PNG frames (same size) into an H.264 MP4 through a temporary sequencer scene."""
    first = _read_png(frames[0])
    h, w = first.shape[:2]
    tmp = bpy.data.scenes.new("GT_DLSS_Encode")
    try:
        r = tmp.render
        r.resolution_x, r.resolution_y, r.resolution_percentage = w - (w % 2), h - (h % 2), 100
        r.fps, r.fps_base = fps, fps_base
        tmp.view_settings.view_transform = 'Standard'    # the PNGs are already display colours
        tmp.view_settings.look = 'None'
        se = tmp.sequence_editor_create()
        strip = se.strips.new_image("frames", frames[0], 1, 1, fit_method='ORIGINAL')
        for f in frames[1:]:
            strip.elements.append(os.path.basename(f))
        tmp.frame_start, tmp.frame_end = 1, len(frames)
        r.use_sequencer = True
        im = r.image_settings
        if hasattr(im, "media_type"):
            im.media_type = 'VIDEO'
        im.file_format = 'FFMPEG'
        r.ffmpeg.format = 'MPEG4'
        r.ffmpeg.codec = 'H264'
        r.ffmpeg.constant_rate_factor = 'HIGH'
        r.use_file_extension = False
        r.filepath = movie_path
        bpy.ops.render.render(animation=True, scene=tmp.name)
    finally:
        bpy.data.scenes.remove(tmp)


def frame_layers(paths, frames):
    """Layers for write_jsx (top layer first): the last frame on top, the first at the bottom,
    each named after its frame number."""
    layers = [(path, str(frame), True) for path, frame in zip(paths, frames)]
    layers.reverse()
    return layers


class GTOOLS_OT_dlss_render(bpy.types.Operator):
    """Render through the viewport with NVIDIA DLSS (Cycles): fast previews of stills and
    animations. Esc stops it"""
    bl_idname = "render.gtools_dlss_render"
    bl_label = "DLSS Render"

    animation: BoolProperty(name="Animation", default=False, options={'SKIP_SAVE'})

    MIN_WAIT = 0.4      # seconds after a frame change before a frame can be saved
    SETTLE = 0.6        # seconds without visible change = the viewport finished its samples
    TOLERANCE = 0.1     # mean difference (0-255) below which two redraws count as the same
    WARMUP = 8.0        # first frame: wait up to this long to see Cycles start drawing

    @classmethod
    def description(cls, context, props):
        if props.animation:
            return "Render the frame range through the viewport with DLSS (PNG frames + MP4). Esc stops it"
        return "Render the current frame through the viewport with DLSS (PNG). Esc stops it"

    @classmethod
    def poll(cls, context):
        problem = dlss_problem(context)
        if problem:
            cls.poll_message_set(problem)
            return False
        return context.window is not None

    def invoke(self, context, event):
        found = _view3d(context)
        if found is None:
            self.report({'ERROR'}, "No 3D View to render with")
            return {'CANCELLED'}
        scene = context.scene
        s = _settings(context)
        self.win, self.area, self.region, self.space = found
        self.rv3d = self.space.region_3d
        self.folder = _export_folder(context, s, self.animation)
        self.shot = os.path.join(self.folder, "_capture.png")
        if self.animation:
            self.frames = list(range(scene.frame_start, scene.frame_end + 1, max(1, scene.frame_step)))
        else:
            self.frames = [scene.frame_current]
        self.saved = []
        self.slow = 0
        self.crop = None
        self.capturing = False
        self.last = None
        self.draws = 0
        self.last_change = 0.0
        self.one_to_one = True
        self.handle = None

        sp, ov, cy = self.space, self.space.overlay, scene.cycles
        self.snap = []
        self.snap += _snapshot(sp.shading, ("type",))
        self.snap += _snapshot(ov, ("show_overlays",))
        self.snap += _snapshot(sp, ("show_gizmo", "show_region_ui", "show_region_toolbar", "show_region_header",
                                    "show_region_tool_header"))
        self.snap += _snapshot(self.rv3d, ("view_perspective", "view_camera_zoom", "view_camera_offset",
                                           "view_location", "view_rotation", "view_distance"))
        self.snap += _snapshot(cy, ("device", "use_preview_denoising", "preview_denoiser"))
        self.frame_before = scene.frame_current

        try:
            cy.device = 'GPU'
            cy.use_preview_denoising = True
            cy.preview_denoiser = 'DLSS'
            sp.shading.type = 'RENDERED'
            ov.show_overlays = False
            for name in ("show_gizmo", "show_region_ui", "show_region_toolbar", "show_region_header",
                         "show_region_tool_header"):
                if hasattr(sp, name):
                    setattr(sp, name, False)
            self.rv3d.view_perspective = 'CAMERA'
        except Exception as e:
            _restore(self.snap)
            self.report({'ERROR'}, "DLSS Render: %s" % e)
            return {'CANCELLED'}

        self.state = 'ZOOM'
        self.index = 0
        wm = context.window_manager
        self.timer = wm.event_timer_add(0.25, window=self.win)
        wm.modal_handler_add(self)
        wm.progress_begin(0, len(self.frames))
        self._status(context, "preparing the viewport")
        return {'RUNNING_MODAL'}

    # -- helpers -----------------------------------------------------------

    def _status(self, context, text):
        try:
            context.workspace.status_text_set("DLSS Render: %s   (Esc to stop)" % text)
        except Exception:
            pass

    def _override(self):
        return bpy.context.temp_override(window=self.win, area=self.area, region=self.region)

    def _measure(self, context):
        """Crop box of the camera frame in region pixels, clamped, and whether it fits whole."""
        rect = _camera_rect(context.scene, self.region, self.rv3d)
        if rect is None:
            return None, False
        w, h = self.region.width, self.region.height
        fits = rect[0] >= -0.5 and rect[1] >= -0.5 and rect[2] <= w + 0.5 and rect[3] <= h + 0.5
        x0, y0 = max(0, int(round(rect[0]))), max(0, int(round(rect[1])))
        x1, y1 = min(w, int(round(rect[2]))), min(h, int(round(rect[3])))
        return (x0, y0, x1, y1), fits

    def _capture(self):
        """Grab the camera frame from the screen. The viewport's own framebuffer can't be used:
        draw handlers only see the overlay layer, the Cycles picture is composited later."""
        if os.path.exists(self.shot):
            os.remove(self.shot)
        with bpy.context.temp_override(window=self.win, area=self.area):
            bpy.ops.screen.screenshot_area(filepath=self.shot, check_existing=False)
        img = _read_png(self.shot)
        if img is None:
            return None
        # the region inside the area picture (the picture's row 0 is the top)
        rx = self.region.x - self.area.x
        ry = self.region.y - self.area.y
        x0, y0, x1, y1 = self.crop
        ah = img.shape[0]
        return img[max(0, ah - (ry + y1)):ah - (ry + y0), rx + x0:rx + x1, :3].copy()

    # -- modal ---------------------------------------------------------------

    def modal(self, context, event):
        if event.type == 'ESC':
            self.finish(context, cancelled=True)
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'RUNNING_MODAL'}
        try:
            return self.step(context)
        except Exception as e:
            self.report({'ERROR'}, "DLSS Render: %s" % e)
            self.finish(context, cancelled=True)
            return {'CANCELLED'}

    def step(self, context):
        scene = context.scene
        s = _settings(context)
        now = time.time()
        self.area.tag_redraw()

        # The view only updates on redraw, so every view change is measured on the next tick.
        if self.state == 'ZOOM':
            with self._override():
                bpy.ops.view3d.zoom_camera_1_to_1()
            self.state = 'MEASURE'
            return {'RUNNING_MODAL'}
        if self.state == 'MEASURE':
            self.crop, fits = self._measure(context)
            if fits:
                self.one_to_one = True
                self.state = 'NEXT'
            else:                           # bigger than the area: fit the frame instead
                self.one_to_one = False
                with self._override():
                    bpy.ops.view3d.view_center_camera()
                self.state = 'MEASURE_FIT'
            return {'RUNNING_MODAL'}
        if self.state == 'MEASURE_FIT':
            self.crop, _fits = self._measure(context)
            self.state = 'NEXT'
            return {'RUNNING_MODAL'}

        if self.state == 'NEXT':
            if self.crop is None or self.crop[2] - self.crop[0] < 8 or self.crop[3] - self.crop[1] < 8:
                raise RuntimeError("The camera frame is not visible in the 3D View")
            if self.index >= len(self.frames):
                self.finish(context, cancelled=False)
                return {'FINISHED'}
            scene.frame_set(self.frames[self.index])
            self.t0 = self.last_change = now
            self.draws = 0
            self.changes = 0
            self.last = None
            self.capturing = True
            self.state = 'WAIT'
            self._status(context, "frame %d (%d / %d)" % (self.frames[self.index], self.index + 1,
                                                            len(self.frames)))
            return {'RUNNING_MODAL'}

        if self.state == 'WAIT':
            if now - self.t0 < self.MIN_WAIT:
                return {'RUNNING_MODAL'}
            img = self._capture()
            if img is not None:
                if self.last is not None and (self.last.shape != img.shape or float(
                        np.abs(img.astype(np.int16) - self.last.astype(np.int16)).mean()) > self.TOLERANCE):
                    self.last_change = now
                    self.changes += 1
                self.last = img
                self.draws += 1
            # The first frame must show Cycles starting to draw (kernels and DLSS load first),
            # or a still grey viewport would count as finished.
            started = self.index > 0 or self.changes > 0 or now - self.t0 >= self.WARMUP
            settled = (started and self.draws >= 2 and self.last is not None
                       and now - self.last_change >= self.SETTLE)
            timed_out = now - self.t0 > s.max_wait and self.last is not None
            if settled or timed_out:
                if timed_out and not settled:
                    self.slow += 1
                self.capturing = False
                frame = self.frames[self.index]
                name = "frame_%04d.png" % frame if self.animation else "dlss_%04d.png" % frame
                path = os.path.join(self.folder, name)
                _write_png(path, self.last)
                self.saved.append(path)
                self.index += 1
                context.window_manager.progress_update(self.index)
                self.state = 'NEXT'
            return {'RUNNING_MODAL'}
        return {'RUNNING_MODAL'}

    def finish(self, context, cancelled):
        wm = context.window_manager
        try:
            wm.event_timer_remove(self.timer)
        except Exception:
            pass
        wm.progress_end()
        try:
            context.workspace.status_text_set(None)
        except Exception:
            pass
        self.capturing = False
        if os.path.exists(self.shot):
            try:
                os.remove(self.shot)
            except OSError:
                pass
        _restore(self.snap)
        scene = context.scene
        if scene.frame_current != self.frame_before:
            scene.frame_set(self.frame_before)

        movie = None
        if self.animation and not cancelled and _settings(context).make_movie and len(self.saved) > 1:
            movie = os.path.join(self.folder, os.path.basename(self.folder) + ".mp4")
            try:
                encode_mp4(self.saved, movie, scene.render.fps, scene.render.fps_base)
            except Exception as e:
                self.report({'WARNING'}, "Frames saved, but the MP4 failed: %s" % e)
                movie = None

        sent = False
        if self.saved and not cancelled and _settings(context).open_photoshop:
            sent = self._send_to_photoshop(context)

        if self.saved:
            h, w = _read_png(self.saved[0]).shape[:2]
            size = "%d × %d" % (w, h)
            if not getattr(self, "one_to_one", True):
                size += " (frame bigger than the 3D View: maximize it for full resolution)"
            msg = "DLSS: %d frame%s, %s, in %s" % (len(self.saved), "" if len(self.saved) == 1 else "s", size,
                                                   movie or self.folder)
            if self.slow:
                msg += " (%d hit the Max Wait)" % self.slow
            if sent:
                msg += ", sent to Photoshop"
            self.report({'WARNING'} if cancelled else {'INFO'}, ("Stopped. " if cancelled else "") + msg)
        elif cancelled:
            self.report({'WARNING'}, "DLSS Render stopped")

    def _send_to_photoshop(self, context):
        """Open the saved frames as layers of one PSD: first frame at the bottom, last on top,
        every layer named after its frame number."""
        ps = find_photoshop(context)
        if ps is None:
            self.report({'WARNING'}, "Photoshop not found (set its path in the G-Tools preferences)")
            return False
        layers = frame_layers(self.saved, self.frames)
        base = os.path.basename(os.path.normpath(self.folder))
        jsx = os.path.join(self.folder, base + ".jsx")
        write_jsx(jsx, layers, os.path.join(self.folder, base + ".psd"))
        try:
            subprocess.Popen([ps, jsx])
        except OSError as e:
            self.report({'WARNING'}, "Could not start Photoshop: %s" % e)
            return False
        return True


class VIEW3D_PT_gtools_dlss(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "G-Tools"
    bl_label = "DLSS Render"
    bl_order = 11

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        s = _settings(context)
        problem = dlss_problem(context)
        if problem:
            layout.label(text=problem, icon='ERROR')
            if scene.render.engine != 'CYCLES':
                layout.prop(scene.render, "engine")
                return

        col = layout.column()
        col.use_property_split = True
        col.use_property_decorate = False
        cy = scene.cycles
        col.prop(cy, "preview_samples", text="Samples")
        if hasattr(cy, "preview_denoising_upscale_quality"):
            col.prop(cy, "preview_denoising_upscale_quality", text="Upscale Mode")
        col.prop(s, "max_wait")
        col.prop(s, "output_dir")
        sub = col.column(align=True)
        sub.prop(scene, "frame_start", text="Frames")
        sub.prop(scene, "frame_end", text="End")
        col.prop(s, "make_movie")
        col.prop(s, "open_photoshop")

        row = layout.row(align=True)
        row.scale_y = 1.5
        row.operator(GTOOLS_OT_dlss_render.bl_idname, text="Image", icon='RENDER_STILL').animation = False
        row.operator(GTOOLS_OT_dlss_render.bl_idname, text="Animation", icon='RENDER_ANIMATION').animation = True
        layout.label(text="Maximize the 3D View for full size", icon='INFO')


classes = (GTOOLS_DLSSSettings, GTOOLS_OT_dlss_render, VIEW3D_PT_gtools_dlss)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.gtools_dlss = PointerProperty(type=GTOOLS_DLSSSettings)


def unregister():
    del bpy.types.Scene.gtools_dlss
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
