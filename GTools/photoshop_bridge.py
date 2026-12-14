"""Photoshop Bridge: render the active camera with compositing passes and open them
in Photoshop as layers of one document.

Passes (PNG, 8 or 16 bit, transparent background), all from ONE render:
  Beauty          the scene's own engine and color management, film transparent
  Clown Object    flat random colour per object    } from the Cryptomatte passes, so
  Clown Material  flat random colour per material  } alpha cut-outs and transparency
                  match the beauty (alpha = beauty alpha); hard edges by default
  Mist            Blender's Mist pass (near = black, far = white), shaped by the World's
                  mist settings (Start, Depth, Falloff), editable in the panel
  AO              Ambient Occlusion pass (grey, alpha = beauty alpha), Multiply blend mode;
                  distance from the World (Cycles) or the view layer (EEVEE)
  Alpha           alpha of the beauty render (white = object)

The render is written as a multilayer EXR (Blender 5: every pass is its own part)
read with OpenImageIO, bundled with Blender, and the beauty is saved again as PNG
through `save_render`, so it keeps the scene's view transform. Every render setting
touched is restored afterwards.

Photoshop is driven with a generated ExtendScript (.jsx) passed to Photoshop.exe:
it opens the PNGs, stacks them as layers (Beauty on top, the rest hidden) and saves
a PSD next to them.
"""

import glob
import os
import subprocess
import sys
import tempfile
import time

import bpy
import numpy as np
from bpy.props import BoolProperty, EnumProperty, FloatProperty, PointerProperty, StringProperty

ADDON_ID = __package__


# ---------------------------------------------------------------------------
# Settings

class GTOOLS_BridgeSettings(bpy.types.PropertyGroup):
    output_dir: StringProperty(
        name="Folder",
        description="Where the passes are saved (a subfolder is made for every export). "
                    "Relative paths need a saved .blend; otherwise the temp folder is used",
        default="//Bridge/", subtype='DIR_PATH',
    )
    color_depth: EnumProperty(
        name="Bit Depth",
        items=(('8', "8 bit", "8 bits per channel"), ('16', "16 bit", "16 bits per channel")),
        default='16',
    )
    use_beauty: BoolProperty(name="Beauty", description="Final render with transparent background", default=True)
    use_clown_object: BoolProperty(
        name="Clown Object", description="Flat random colour per object, for selections", default=True)
    use_clown_material: BoolProperty(
        name="Clown Material", description="Flat random colour per material, for selections", default=False)
    use_mist: BoolProperty(
        name="Mist", description="Mist pass: near = black, far = white (World mist settings)", default=True)
    use_ao: BoolProperty(
        name="AO", description="Ambient Occlusion pass, set to Multiply in Photoshop (transparent outside the "
                               "objects)", default=False)
    use_alpha: BoolProperty(name="Alpha", description="Object mask, white = object", default=True)
    clown_aa: BoolProperty(
        name="Clown Anti-Aliasing",
        description="Blend the colours where objects meet. Off gives one exact colour per pixel, so the "
                    "Magic Wand picks clean selections (the alpha always follows the beauty)",
        default=False,
    )
    open_photoshop: BoolProperty(
        name="Open in Photoshop",
        description="Stack the passes as layers in Photoshop and save a PSD next to the PNGs",
        default=True,
    )

    @property
    def use_clown(self):
        return self.use_clown_object or self.use_clown_material


def _settings(context):
    return context.scene.gtools_bridge


# ---------------------------------------------------------------------------
# Saving and restoring render settings

def _snapshot(obj, names):
    return [(obj, n, getattr(obj, n)) for n in names if hasattr(obj, n)]


def _restore(snap):
    for obj, name, value in snap:
        try:
            setattr(obj, name, value)
        except Exception:
            pass


def _render_state(scene, view_layer):
    r = scene.render
    snap = []
    snap += _snapshot(r, ("film_transparent", "filepath", "use_single_layer", "use_file_extension"))
    # media_type / file_format first: changing them resets the depth and mode
    snap += _snapshot(r.image_settings, ("media_type", "file_format", "color_mode", "color_depth", "exr_codec",
                                         "compression"))
    snap += _snapshot(view_layer, ("use_pass_mist", "use_pass_ambient_occlusion", "use_pass_combined",
                                   "use_pass_cryptomatte_object", "use_pass_cryptomatte_material",
                                   "pass_cryptomatte_depth"))
    return snap


def _set_png(scene, depth, rgba=True):
    im = scene.render.image_settings
    if hasattr(im, "media_type"):
        im.media_type = 'IMAGE'
    im.file_format = 'PNG'
    im.color_mode = 'RGBA' if rgba else 'BW'
    im.color_depth = depth
    im.compression = 15


# ---------------------------------------------------------------------------
# Image helpers (OpenImageIO)

def _read_exr(path):
    """{channel name: 2D float array, top row first}."""
    import OpenImageIO as oiio
    inp = oiio.ImageInput.open(path)
    if inp is None:
        raise RuntimeError("Could not read the render passes: " + oiio.geterror())
    # Blender 5 writes every pass as its own part (subimage) of the EXR
    channels = {}
    sub = 0
    while inp.seek_subimage(sub, 0):
        spec = inp.spec()
        data = inp.read_image(sub, 0, 0, spec.nchannels, oiio.FLOAT)
        if data is not None:
            data = np.asarray(data, dtype=np.float32).reshape(spec.height, spec.width, spec.nchannels)
            for c, n in enumerate(spec.channelnames):
                channels[n] = data[:, :, c]
        sub += 1
    inp.close()
    if not channels:
        raise RuntimeError("The render passes are empty")
    return channels


def _find(channels, view_layer, suffix):
    """Channel of the active view layer ending in `suffix` (case-insensitive)."""
    suffix = suffix.lower()
    prefix = view_layer + "."
    for strict in (True, False):
        for name, data in channels.items():
            if strict and not name.startswith(prefix):
                continue
            if name.lower().endswith(suffix):
                return data
    return None


def _write_png(path, values, depth):
    """values: float array 0..1, (h, w) or (h, w, channels), top row first."""
    import OpenImageIO as oiio
    values = np.clip(np.nan_to_num(values), 0.0, 1.0)
    if values.ndim == 2:
        values = values[:, :, None]
    if depth == '16':
        arr, fmt = (values * 65535.0 + 0.5).astype(np.uint16), oiio.UINT16
    else:
        arr, fmt = (values * 255.0 + 0.5).astype(np.uint8), oiio.UINT8
    h, w, n = arr.shape
    spec = oiio.ImageSpec(w, h, n, fmt)
    if n == 4:
        spec.alpha_channel = 3
        spec.attribute("oiio:UnassociatedAlpha", 1)    # colours are not premultiplied
    out = oiio.ImageOutput.create(path)
    if out is None or not out.open(path, spec):
        raise RuntimeError("Could not write " + path)
    out.write_image(np.ascontiguousarray(arr))
    out.close()


# ---------------------------------------------------------------------------
# Clown passes from Cryptomatte

def _id_colors(ids):
    """Bright random colour per Cryptomatte ID (float hash), as (n, 3)."""
    bits = np.ascontiguousarray(ids, dtype=np.float32).view(np.uint32).astype(np.uint64)
    h = (bits * np.uint64(2654435761)) & np.uint64(0xFFFFFFFF)
    h ^= h >> np.uint64(15)
    h = (h * np.uint64(2246822519)) & np.uint64(0xFFFFFFFF)
    h ^= h >> np.uint64(13)
    hue = (h & np.uint64(0xFFFF)).astype(np.float64) / 65536.0
    sat = 0.55 + ((h >> np.uint64(16)) & np.uint64(0xFF)).astype(np.float64) / 255.0 * 0.45
    val = 0.65 + ((h >> np.uint64(24)) & np.uint64(0xFF)).astype(np.float64) / 255.0 * 0.35
    i = np.floor(hue * 6.0).astype(np.int64) % 6
    f = hue * 6.0 - np.floor(hue * 6.0)
    p, q, t = val * (1 - sat), val * (1 - f * sat), val * (1 - (1 - f) * sat)
    r = np.choose(i, [val, q, p, p, t, val])
    g = np.choose(i, [t, val, val, q, p, p])
    b = np.choose(i, [p, p, t, val, val, q])
    return np.stack([r, g, b], axis=1).astype(np.float32)


def _crypto_ranks(channels, view_layer, kind):
    """(ids, coverage) arrays (h, w, ranks); coverage is 0 for ID 0 (nothing)."""
    ranks = []
    for level in range(16):
        r = _find(channels, view_layer, "Crypto%s%02d.r" % (kind, level))
        if r is None:
            break
        ranks.append((r, _find(channels, view_layer, "Crypto%s%02d.g" % (kind, level))))
        ranks.append((_find(channels, view_layer, "Crypto%s%02d.b" % (kind, level)),
                      _find(channels, view_layer, "Crypto%s%02d.a" % (kind, level))))
    ranks = [(i, c) for i, c in ranks if i is not None and c is not None]
    if not ranks:
        return None, None
    ids = np.stack([i for i, _ in ranks], axis=2)
    cov = np.stack([c for _, c in ranks], axis=2)
    cov = np.where(ids == 0.0, 0.0, np.maximum(cov, 0.0))     # ID 0 = nothing / background
    return ids, cov


def clown_image(channels, view_layer, kind, alpha, antialias):
    """RGBA clown image from the Crypto<kind>NN layers. kind = 'Object' or 'Material'."""
    ids, cov = _crypto_ranks(channels, view_layer, kind)
    if ids is None:
        return None
    uniq, inverse = np.unique(ids, return_inverse=True)
    palette = _id_colors(uniq)
    colors = palette[inverse.reshape(ids.shape)]                # (h, w, ranks, 3)
    if antialias:
        total = cov.sum(axis=2, keepdims=True)
        rgb = (colors * cov[..., None]).sum(axis=2) / np.maximum(total, 1e-8)
    else:
        best = np.argmax(cov, axis=2)                           # strongest ID of the pixel
        rgb = np.take_along_axis(colors, best[:, :, None, None], axis=2)[:, :, 0, :]
    covered = cov.sum(axis=2) > 0.0
    a = np.where(covered, alpha, 0.0)
    rgb[~covered] = 0.0
    return np.concatenate([rgb, a[:, :, None]], axis=2)


# ---------------------------------------------------------------------------
# Photoshop

def find_photoshop(context):
    prefs = context.preferences.addons.get(ADDON_ID)
    custom = getattr(prefs.preferences, "photoshop_path", "") if prefs else ""
    if custom:
        path = bpy.path.abspath(custom)
        if os.path.isdir(path):
            path = os.path.join(path, "Photoshop.exe")
        return path if os.path.isfile(path) else None
    if sys.platform != "win32":
        return None
    found = []
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                root = winreg.OpenKey(hive, r"SOFTWARE\Adobe\Photoshop")
            except OSError:
                continue
            i = 0
            while True:
                try:
                    ver = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(root, ver) as k:
                        app = winreg.QueryValueEx(k, "ApplicationPath")[0]
                    exe = os.path.join(app, "Photoshop.exe")
                    if os.path.isfile(exe):
                        found.append((float(ver) if ver.replace(".", "", 1).isdigit() else 0.0, exe))
                except OSError:
                    pass
    except ImportError:
        pass
    if not found:
        for exe in glob.glob(os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                                          "Adobe", "Adobe Photoshop*", "Photoshop.exe")):
            found.append((0.0, exe))
        found.sort(key=lambda f: f[1])
    if not found:
        return None
    found.sort(key=lambda f: f[0])
    return found[-1][1]


def _js_str(path):
    return '"' + path.replace("\\", "/").replace('"', '\\"') + '"'


def write_jsx(path, layers, psd_path):
    """layers: [(png path, layer name, visible[, blend mode])], top layer first.
    Blend mode = a Photoshop BlendMode name such as "MULTIPLY" (default normal)."""
    order = list(reversed(layers))          # open the bottom one as the document
    items = ",\n    ".join("[%s, %s, %s, %s]" % (_js_str(lay[0]), _js_str(lay[1]), "true" if lay[2] else "false",
                                                _js_str(lay[3] if len(lay) > 3 else ""))
                           for lay in order)
    script = """#target photoshop
// Generated by G-Tools Photoshop Bridge
(function () {
  var old = app.displayDialogs;
  app.displayDialogs = DialogModes.NO;
  var layers = [
    %(items)s
  ];
  try {
    var doc = open(new File(layers[0][0]));
    if (doc.mode != DocumentMode.RGB) doc.changeMode(ChangeMode.RGB);
    var base = doc.activeLayer;
    if (base.isBackgroundLayer) base.isBackgroundLayer = false;
    base.name = layers[0][1];
    base.visible = layers[0][2];
    if (layers[0][3]) base.blendMode = BlendMode[layers[0][3]];
    for (var i = 1; i < layers.length; i++) {
      var src = open(new File(layers[i][0]));
      src.activeLayer.duplicate(doc, ElementPlacement.PLACEATBEGINNING);
      src.close(SaveOptions.DONOTSAVECHANGES);
      app.activeDocument = doc;
      var lay = doc.layers[0];
      lay.name = layers[i][1];
      lay.visible = layers[i][2];
      if (layers[i][3]) lay.blendMode = BlendMode[layers[i][3]];
    }
    doc.activeLayer = doc.layers[0];
    var opts = new PhotoshopSaveOptions();
    opts.layers = true;
    opts.embedColorProfile = true;
    doc.saveAs(new File(%(psd)s), opts, false, Extension.LOWERCASE);
    app.bringToFront();
  } catch (e) {
    alert("G-Tools Photoshop Bridge:\\n" + e);
  }
  app.displayDialogs = old;
})();
""" % {"items": items, "psd": _js_str(psd_path)}
    with open(path, "w", encoding="utf-8") as f:
        f.write(script)


# ---------------------------------------------------------------------------
# Operators

def _safe(name):
    keep = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
    return keep.strip("_") or "untitled"


def _export_folder(context, settings):
    base = settings.output_dir or "//Bridge/"
    if base.startswith("//") and not bpy.data.filepath:
        base = os.path.join(tempfile.gettempdir(), "GTools_Bridge")
    base = bpy.path.abspath(base)
    blend = bpy.path.display_name_from_filepath(bpy.data.filepath) or "untitled"
    cam = context.scene.camera.name
    folder = os.path.join(base, "%s_%s_%s" % (_safe(blend), _safe(cam), time.strftime("%Y%m%d_%H%M%S")))
    os.makedirs(folder, exist_ok=True)
    return folder


class GTOOLS_OT_photoshop_bridge(bpy.types.Operator):
    """Render the active camera with Beauty, Clown, Mist, AO and Alpha passes (PNG) and stack
    them as layers in Photoshop"""
    bl_idname = "render.gtools_photoshop_bridge"
    bl_label = "Render to Photoshop"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        if context.scene.camera is None:
            cls.poll_message_set("The scene has no active camera")
            return False
        return True

    def execute(self, context):
        s = _settings(context)
        if not (s.use_beauty or s.use_clown or s.use_mist or s.use_ao or s.use_alpha):
            self.report({'WARNING'}, "No pass selected")
            return {'CANCELLED'}
        if (s.use_clown or s.use_mist or s.use_ao) and context.scene.render.engine == 'BLENDER_WORKBENCH':
            self.report({'ERROR'}, "Clown, Mist and AO passes need EEVEE or Cycles")
            return {'CANCELLED'}
        if context.window:
            context.window.cursor_set('WAIT')
        try:
            folder, layers = self.render_passes(context, s)
        except Exception as e:
            self.report({'ERROR'}, "Photoshop Bridge: %s" % e)
            return {'CANCELLED'}
        finally:
            if context.window:
                context.window.cursor_set('DEFAULT')

        if not s.open_photoshop:
            self.report({'INFO'}, "Passes saved in " + folder)
            return {'FINISHED'}
        ps = find_photoshop(context)
        if ps is None:
            self.report({'WARNING'}, "Photoshop not found (set its path in the G-Tools preferences). "
                                     "Passes saved in " + folder)
            self._open_folder(folder)
            return {'FINISHED'}
        base = os.path.basename(os.path.normpath(folder))
        jsx = os.path.join(folder, base + ".jsx")
        write_jsx(jsx, layers, os.path.join(folder, base + ".psd"))
        try:
            subprocess.Popen([ps, jsx])
        except OSError as e:
            self.report({'ERROR'}, "Could not start Photoshop: %s" % e)
            return {'CANCELLED'}
        self.report({'INFO'}, "Sent %d layers to Photoshop (%s)" % (len(layers), folder))
        return {'FINISHED'}

    @staticmethod
    def _open_folder(folder):
        try:
            if sys.platform == "win32":
                os.startfile(folder)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception:
            pass

    def render_passes(self, context, s):
        scene = context.scene
        view_layer = context.view_layer
        r = scene.render
        folder = _export_folder(context, s)
        stem = os.path.basename(os.path.normpath(folder))
        depth = s.color_depth
        layers = []                         # (path, name, visible), top first
        snap = _render_state(scene, view_layer)
        try:
            r.use_single_layer = True       # only the active view layer
            r.film_transparent = True
            view_layer.use_pass_combined = True
            if s.use_mist:
                view_layer.use_pass_mist = True
            if s.use_clown_object:
                view_layer.use_pass_cryptomatte_object = True
            if s.use_clown_material:
                view_layer.use_pass_cryptomatte_material = True
            if s.use_ao:
                view_layer.use_pass_ambient_occlusion = True
            need_exr = s.use_mist or s.use_ao or s.use_alpha or s.use_clown
            if need_exr:
                im = r.image_settings
                if hasattr(im, "media_type"):           # 5.x: multilayer is a media type
                    im.media_type = 'MULTI_LAYER_IMAGE'
                else:
                    im.file_format = 'OPEN_EXR_MULTILAYER'
                im.color_depth = '32'
                r.use_file_extension = True
                r.filepath = os.path.join(folder, "_passes_")
            bpy.ops.render.render(write_still=need_exr)
            result = bpy.data.images.get("Render Result")
            if result is None:
                raise RuntimeError("The render did not finish")

            if s.use_beauty:
                _set_png(scene, depth)
                path = os.path.join(folder, stem + "_beauty.png")
                result.save_render(filepath=path, scene=scene)
                layers.append((path, "Beauty", True))

            if need_exr:
                exrs = sorted(glob.glob(os.path.join(folder, "_passes_*.exr")))
                if not exrs:
                    raise RuntimeError("The render passes were not written")
                channels = _read_exr(exrs[-1])
                for f in exrs:
                    try:
                        os.remove(f)
                    except OSError:
                        pass
                vl = view_layer.name
                alpha = _find(channels, vl, "Combined.A")
                if alpha is None:
                    raise RuntimeError("No alpha in the render result")

                for use, kind in ((s.use_clown_object, "Object"), (s.use_clown_material, "Material")):
                    if not use:
                        continue
                    img = clown_image(channels, vl, kind, alpha, s.clown_aa)
                    if img is None:
                        raise RuntimeError("No Cryptomatte %s pass in the render result" % kind.lower())
                    path = os.path.join(folder, "%s_clown_%s.png" % (stem, kind.lower()))
                    _write_png(path, img, depth)
                    layers.append((path, "Clown " + kind, False))

                if s.use_mist:
                    mist = _find(channels, vl, "Mist.Z")
                    if mist is None:
                        raise RuntimeError("No Mist pass in the render result (%s)" % ", ".join(channels))
                    path = os.path.join(folder, stem + "_mist.png")
                    _write_png(path, mist, depth)
                    layers.append((path, "Mist", False))

                if s.use_ao:
                    ao = _find(channels, vl, "Ambient Occlusion.R")     # "AO.R" in older versions
                    if ao is None:
                        ao = _find(channels, vl, ".AO.R")
                    if ao is None:
                        raise RuntimeError("No AO pass in the render result (%s)" % ", ".join(channels))
                    # grey AO, transparent outside the objects: Multiply only darkens the beauty.
                    # The pass is premultiplied by the coverage: undo it, or the edges get a dark halo
                    ao = np.where(alpha > 1e-4, ao / np.maximum(alpha, 1e-4), 1.0)
                    rgb = np.repeat(ao[:, :, None], 3, axis=2)
                    path = os.path.join(folder, stem + "_ao.png")
                    _write_png(path, np.concatenate([rgb, alpha[:, :, None]], axis=2), depth)
                    layers.append((path, "AO", False, "MULTIPLY"))

                if s.use_alpha:
                    path = os.path.join(folder, stem + "_alpha.png")
                    _write_png(path, alpha, depth)
                    layers.append((path, "Alpha", False))
        finally:
            _restore(snap)
        return folder, layers


class GTOOLS_OT_bridge_scale_resolution(bpy.types.Operator):
    """Multiply the render resolution (X and Y), keeping the aspect ratio"""
    bl_idname = "render.gtools_bridge_scale_resolution"
    bl_label = "Scale Resolution"
    bl_options = {'REGISTER', 'UNDO'}

    factor: FloatProperty(name="Factor", default=2.0, min=0.01, max=100.0)

    @classmethod
    def description(cls, context, props):
        if props.factor < 1.0:
            return "Halve the render resolution (X and Y)"
        return "Double the render resolution (X and Y)"

    def execute(self, context):
        r = context.scene.render
        x = round(r.resolution_x * self.factor)
        y = round(r.resolution_y * self.factor)
        if min(x, y) < 4 or max(x, y) > 65536:
            self.report({'WARNING'}, "Resolution out of range (4 - 65536)")
            return {'CANCELLED'}
        r.resolution_x, r.resolution_y = x, y
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Panel

class VIEW3D_PT_gtools_bridge(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "G-Tools"
    bl_label = "Photoshop Bridge"
    bl_order = 10

    def draw(self, context):
        s = _settings(context)
        layout = self.layout

        col = layout.column(align=True)
        row = col.row(align=True)
        row.prop(s, "use_beauty", toggle=True)
        row.prop(s, "use_alpha", toggle=True)
        row.prop(s, "use_mist", toggle=True)
        row.prop(s, "use_ao", toggle=True)
        row = col.row(align=True)
        row.prop(s, "use_clown_object", text="Clown Object", toggle=True)
        row.prop(s, "use_clown_material", text="Clown Material", toggle=True)

        col = layout.column()
        col.use_property_split = True
        col.use_property_decorate = False
        col.prop(s, "color_depth", expand=True)
        if s.use_clown:
            col.prop(s, "clown_aa")
        if (s.use_clown or s.use_mist or s.use_ao) and context.scene.render.engine == 'BLENDER_WORKBENCH':
            col.label(text="Clown, Mist and AO need EEVEE or Cycles", icon='ERROR')
        col.prop(s, "output_dir")
        col.prop(s, "open_photoshop")

        if s.use_mist:
            box = layout.box()
            box.label(text="Mist Pass", icon='WORLD')
            world = context.scene.world
            if world is None:
                box.label(text="The scene has no World", icon='ERROR')
            else:
                bcol = box.column()
                bcol.use_property_split = True
                bcol.use_property_decorate = False
                mist = world.mist_settings
                sub = bcol.column(align=True)
                sub.prop(mist, "start")
                sub.prop(mist, "depth")
                bcol.prop(mist, "falloff")

        if s.use_ao:
            box = layout.box()
            box.label(text="AO Pass", icon='SHADING_RENDERED')
            bcol = box.column()
            bcol.use_property_split = True
            bcol.use_property_decorate = False
            if context.scene.render.engine == 'CYCLES':
                world = context.scene.world
                if world is None:
                    box.label(text="The scene has no World", icon='ERROR')
                else:
                    bcol.prop(world.light_settings, "distance")
            else:
                bcol.prop(context.view_layer.eevee, "ambient_occlusion_distance", text="Distance")

        r = context.scene.render
        box = layout.box()
        box.label(text="Resolution", icon='FULLSCREEN_ENTER')
        col = box.column(align=True)
        col.prop(r, "resolution_x", text="X")
        col.prop(r, "resolution_y", text="Y")
        row = box.row(align=True)
        row.operator(GTOOLS_OT_bridge_scale_resolution.bl_idname, text="/ 2").factor = 0.5
        row.operator(GTOOLS_OT_bridge_scale_resolution.bl_idname, text="x 2").factor = 2.0
        row.prop(r, "resolution_percentage", text="")

        cam = context.scene.camera
        row = layout.row()
        row.scale_y = 1.5
        row.operator(GTOOLS_OT_photoshop_bridge.bl_idname, icon='RENDER_STILL')
        if cam is None:
            layout.label(text="No active camera", icon='ERROR')
        else:
            pct = r.resolution_percentage / 100.0
            layout.label(text="%s  ·  %d × %d" % (cam.name, int(r.resolution_x * pct), int(r.resolution_y * pct)),
                         icon='CAMERA_DATA')


classes = (GTOOLS_BridgeSettings, GTOOLS_OT_photoshop_bridge, GTOOLS_OT_bridge_scale_resolution,
           VIEW3D_PT_gtools_bridge)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.gtools_bridge = PointerProperty(type=GTOOLS_BridgeSettings)


def unregister():
    del bpy.types.Scene.gtools_bridge
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
