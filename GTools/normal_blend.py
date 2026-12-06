"""Normal Blend (Object Mode, Boolean pie): soft shading transition where one object
sits in / overlaps another (like NormalMagic's blend), as a live Geometry Nodes
modifier (node group GT_NormalBlend).

The object with the modifier takes the normals of the Target object's surface near
where it meets it: every face corner looks up the nearest point on the target
(Sample Nearest Surface of the target's corner normals, so its own sharp edges and
custom normals count) and blends its own normal towards that one by the distance to
the target (1 on the target, 0 at Distance, smoothstep + Falloff exponent). Along the
intersection both objects then shade as one surface. Only normals change.

Operator: select the object(s) to blend, then the target last (active). One
modifier per target; running it again with the same target reuses it.
"""

import bpy

from .curve_patch import _Builder, _sock
from .sharp_subtract import _set_input

NODE_GROUP_NAME = "GT_NormalBlend"
MODIFIER_NAME = "Normal Blend"
VERSION_KEY = "gt_normal_blend_version"
# Bump on every change to the tree: files keep the old group otherwise.
GROUP_VERSION = 1
_ORIG = "gt_nb_normal"


def _build_node_group():
    ng = bpy.data.node_groups.new(NODE_GROUP_NAME, 'GeometryNodeTree')
    if hasattr(ng, "is_modifier"):
        ng.is_modifier = True
    iface = ng.interface
    iface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    iface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    s = iface.new_socket("Target", in_out='INPUT', socket_type='NodeSocketObject')
    s.description = "Object whose surface normals are blended in near where they meet"
    s = iface.new_socket("Distance", in_out='INPUT', socket_type='NodeSocketFloat')
    s.default_value, s.min_value, s.subtype = 0.2, 0.0, 'DISTANCE'
    s.description = "How far from the target the blend reaches"
    s = iface.new_socket("Strength", in_out='INPUT', socket_type='NodeSocketFloat')
    s.default_value, s.min_value, s.max_value, s.subtype = 1.0, 0.0, 1.0, 'FACTOR'
    s.description = "How much of the target's normal is taken at the intersection"
    s = iface.new_socket("Falloff", in_out='INPUT', socket_type='NodeSocketFloat')
    s.default_value, s.min_value, s.max_value = 1.0, 0.05, 10.0
    s.description = "Shape of the transition: below 1 the blend reaches further, above 1 it hugs the intersection"

    b = _Builder(ng)
    b.column(-1600)
    gin = b.node('NodeGroupInput')
    out = {s.name: s for s in gin.outputs}

    # Target surface, in this object's space, as a plain mesh
    b.column(-1300)
    info = b.node('GeometryNodeObjectInfo', transform_space='RELATIVE')
    b.link(out["Target"], _sock(info.inputs, "Object"))
    realize = b.node('GeometryNodeRealizeInstances')
    b.link(_sock(info.outputs, "Geometry"), _sock(realize.inputs, "Geometry"))
    target = _sock(realize.outputs, "Geometry")

    # Keep this object's own corner normals (sharp edges, flat faces, custom normals)
    b.column(-1000)
    store = b.node('GeometryNodeStoreNamedAttribute', domain='CORNER', data_type='FLOAT_VECTOR')
    b.link(out["Geometry"], _sock(store.inputs, "Geometry"))
    _sock(store.inputs, "Name").default_value = _ORIG
    b.link(b.node('GeometryNodeInputNormal').outputs[0], _sock(store.inputs, "Value"))
    geo = _sock(store.outputs, "Geometry")
    own = b.node('GeometryNodeInputNamedAttribute', data_type='FLOAT_VECTOR')
    _sock(own.inputs, "Name").default_value = _ORIG
    own_n = _sock(own.outputs, "Attribute")

    # The target's normal at the nearest point of its surface
    b.column(-700)
    near = b.node('GeometryNodeSampleNearestSurface', data_type='FLOAT_VECTOR')
    b.link(target, _sock(near.inputs, "Mesh"))
    b.link(b.node('GeometryNodeInputNormal').outputs[0], _sock(near.inputs, "Value"))
    b.link(b.node('GeometryNodeInputPosition').outputs[0], _sock(near.inputs, "Sample Position"))
    target_n = _sock(near.outputs, "Value")
    found = _sock(near.outputs, "Is Valid") if any(s.name == "Is Valid" for s in near.outputs) else None

    # Weight: 1 on the target, 0 at Distance
    prox = b.node('GeometryNodeProximity', target_element='FACES')
    b.link(target, _sock(prox.inputs, "Geometry" if any(s.name == "Geometry" for s in prox.inputs) else "Target"))
    dist = _sock(prox.outputs, "Distance")
    b.column(-400)
    ramp = b.node('ShaderNodeMapRange', data_type='FLOAT', interpolation_type='SMOOTHSTEP')
    ramp.clamp = True
    b.link(dist, _sock(ramp.inputs, "Value", 'VALUE'))
    _sock(ramp.inputs, "From Min", 'VALUE').default_value = 0.0
    b.link(out["Distance"], _sock(ramp.inputs, "From Max", 'VALUE'))
    _sock(ramp.inputs, "To Min", 'VALUE').default_value = 1.0
    _sock(ramp.inputs, "To Max", 'VALUE').default_value = 0.0
    w = b.math('POWER', _sock(ramp.outputs, "Result", 'VALUE'), out["Falloff"])
    w = b.math('MULTIPLY', w, out["Strength"])
    if found is not None:  # no target / empty target: nothing changes
        w = b.math('MULTIPLY', w, found)

    b.column(-100)
    mixed = b.lerp(own_n, target_n, w)
    nrm = b.node('ShaderNodeVectorMath', operation='NORMALIZE')
    b.link(mixed, nrm.inputs[0])

    # Faces must be smooth for custom normals to show; the stored normals keep the
    # flat look wherever the blend doesn't reach.
    b.column(200)
    smooth = b.node('GeometryNodeSetShadeSmooth')
    b.link(geo, _sock(smooth.inputs, "Mesh" if any(s.name == "Mesh" for s in smooth.inputs) else "Geometry"))
    _sock(smooth.inputs, "Shade Smooth").default_value = True
    setn = b.node('GeometryNodeSetMeshNormal', mode='FREE', domain='CORNER')
    b.link(_sock(smooth.outputs, "Mesh" if any(s.name == "Mesh" for s in smooth.outputs) else "Geometry"),
           _sock(setn.inputs, "Mesh"))
    b.link(_sock(nrm.outputs, "Vector"), _sock(setn.inputs, "Custom Normal"))
    b.column(500)
    clean = b.node('GeometryNodeRemoveAttribute')
    b.link(_sock(setn.outputs, "Mesh"), _sock(clean.inputs, "Geometry"))
    _sock(clean.inputs, "Name").default_value = _ORIG
    gout = b.node('NodeGroupOutput')
    b.link(_sock(clean.outputs, "Geometry"), gout.inputs[0])
    ng[VERSION_KEY] = GROUP_VERSION
    return ng


def _is_group(ng):
    return ng.bl_idname == 'GeometryNodeTree' and ng.name.startswith(NODE_GROUP_NAME)


def _input_id(ng, name):
    for item in ng.interface.items_tree:
        if item.item_type == 'SOCKET' and item.in_out == 'INPUT' and item.name == name:
            return item.identifier
    raise KeyError(name)


def _get_input(mod, identifier):
    props = getattr(mod, "properties", None)
    socket = getattr(getattr(props, "inputs", None), identifier, None)
    return socket.value if socket is not None else mod[identifier]


def get_node_group():
    """The current group: reused if up to date, otherwise built fresh and swapped in
    for older ones (modifier settings kept by input name)."""
    ng = bpy.data.node_groups.get(NODE_GROUP_NAME)
    if ng is not None and _is_group(ng) and ng.get(VERSION_KEY, 0) >= GROUP_VERSION:
        return ng
    olds = [g for g in bpy.data.node_groups if _is_group(g) and g.get(VERSION_KEY, 0) < GROUP_VERSION]
    for old in olds:
        old.name = old.name + "_outdated"
    new = _build_node_group()
    new.name = NODE_GROUP_NAME
    for old in olds:
        for obj in bpy.data.objects:
            for mod in getattr(obj, "modifiers", []):
                if mod.type != 'NODES' or mod.node_group is not old:
                    continue
                values = {}
                for item in old.interface.items_tree:
                    if item.item_type == 'SOCKET' and item.in_out == 'INPUT' and item.socket_type != 'NodeSocketGeometry':
                        try:
                            values[item.name] = _get_input(mod, item.identifier)
                        except (KeyError, AttributeError, TypeError):
                            pass
                mod.node_group = new
                for name, value in values.items():
                    try:
                        _set_input(mod, _input_id(new, name), value)
                    except (KeyError, AttributeError, TypeError):
                        pass
        if old.users == 0:
            bpy.data.node_groups.remove(old)
    return new


def upgrade_file():
    if any(_is_group(g) and g.get(VERSION_KEY, 0) < GROUP_VERSION for g in bpy.data.node_groups):
        get_node_group()


@bpy.app.handlers.persistent
def _on_load(_dummy):
    upgrade_file()


def _deferred_upgrade():
    try:
        upgrade_file()
    except Exception as ex:  # never break enabling the add-on
        print(f"G-Tools Normal Blend upgrade: {ex}")
    return None


def _place(obj, mod):
    """Last in the stack (after Smooth by Angle, pinned to last) so nothing redoes the
    normals afterwards; an Edge Decal stays after it and reads the blended normals."""
    if hasattr(mod, "use_pin_to_last"):
        mod.use_pin_to_last = True
    obj.modifiers.move(obj.modifiers.find(mod.name), len(obj.modifiers) - 1)
    for other in list(obj.modifiers):
        if other.type == 'NODES' and other.node_group is not None \
                and other.node_group.name.startswith("GT_EdgeDecal"):
            obj.modifiers.move(obj.modifiers.find(other.name), len(obj.modifiers) - 1)


class GTOOLS_OT_normal_blend(bpy.types.Operator):
    """Blend the normals of the selected objects into the active one where they meet, for a soft transition between separate objects (live modifier)"""
    bl_idname = "object.gtools_normal_blend"
    bl_label = "Normal Blend"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(o.type == 'MESH' for o in context.selected_objects)

    def execute(self, context):
        target = context.active_object
        if target is not None and not target.select_get():
            target = None
        receivers = [o for o in context.selected_objects if o.type == 'MESH' and o is not target]
        if not receivers:
            if target is not None and target.type == 'MESH':
                # only one object: add it with no target, to be picked in the modifier
                receivers, target = [target], None
            else:
                self.report({'WARNING'}, "Select the object(s) to blend, then the target last")
                return {'CANCELLED'}
        ng = get_node_group()
        size = max(target.dimensions) if target is not None else 0.0
        for obj in receivers:
            mod = next((m for m in obj.modifiers if m.type == 'NODES' and m.node_group is not None
                        and _is_group(m.node_group) and target is not None
                        and _get_input(m, _input_id(m.node_group, "Target")) == target), None)
            if mod is None:
                mod = obj.modifiers.new(MODIFIER_NAME, 'NODES')
                mod.node_group = ng
                _set_input(mod, _input_id(ng, "Distance"), (size or max(obj.dimensions) or 1.0) * 0.1)
                if target is not None:
                    _set_input(mod, _input_id(ng, "Target"), target)
            elif mod.node_group is not ng:
                mod.node_group = ng
            _place(obj, mod)
        if target is None:
            self.report({'INFO'}, "Normal Blend: pick the Target in the modifier")
        else:
            self.report({'INFO'}, f"Normal Blend: {len(receivers)} object(s) blended into {target.name}")
        return {'FINISHED'}


def register():
    bpy.utils.register_class(GTOOLS_OT_normal_blend)
    if _on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load)
    bpy.app.timers.register(_deferred_upgrade, first_interval=0.1)


def unregister():
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    if bpy.app.timers.is_registered(_deferred_upgrade):
        bpy.app.timers.unregister(_deferred_upgrade)
    bpy.utils.unregister_class(GTOOLS_OT_normal_blend)
