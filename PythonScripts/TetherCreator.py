# TetherCreator.py
# Create weighted translation, rotation, and scale tethers in Maya.

import re
import maya.cmds as cmds


# -----------------------------------------------------------------------------
# Module state
# -----------------------------------------------------------------------------

_WINDOW_NAME = "tetherCreatorWindow"
_UI = {}
_DELETE_WATCH_JOBS = {}
_SCENE_OPEN_JOB = None


# -----------------------------------------------------------------------------
# General helpers
# -----------------------------------------------------------------------------


def _safe_name(value):
    """Convert a node/attribute label into a legal, readable Maya name."""
    value = value.split("|")[-1]
    value = value.replace(":", "_")
    value = re.sub(r"[^A-Za-z0-9_]", "_", value)
    if not value:
        value = "object"
    if value[0].isdigit():
        value = "_" + value
    return value


def _unique_name(base_name):
    """Return a scene-unique node name without relying on Maya's # suffix."""
    if not cmds.objExists(base_name):
        return base_name

    index = 1
    while cmds.objExists("{0}_{1:02d}".format(base_name, index)):
        index += 1
    return "{0}_{1:02d}".format(base_name, index)


def _leaf_name(node):
    return node.split("|")[-1]


def _is_transform_or_joint(node):
    try:
        return cmds.nodeType(node) in ("transform", "joint")
    except Exception:
        return False


def _normalize_selected_object(node):
    """Return a selected transform/joint, or its parent if a shape was selected."""
    if _is_transform_or_joint(node):
        return node

    parents = cmds.listRelatives(node, parent=True, fullPath=True) or []
    if parents and _is_transform_or_joint(parents[0]):
        return parents[0]
    return None


def _get_ordered_selection():
    """Get selection in click order, normalizing shapes/components to transforms."""
    raw_selection = cmds.ls(orderedSelection=True, long=True, objectsOnly=True) or []

    # Fallback for Maya sessions where ordered selection is not available for
    # the current selection. The UI enables selection-order tracking on launch.
    if not raw_selection:
        raw_selection = cmds.ls(selection=True, long=True, objectsOnly=True) or []

    result = []
    seen = set()
    for item in raw_selection:
        normalized = _normalize_selected_object(item)
        if normalized and normalized not in seen:
            result.append(normalized)
            seen.add(normalized)
    return result


def _get_scalar(plug):
    value = cmds.getAttr(plug)
    if isinstance(value, (tuple, list)):
        # Transform scalar channels should be scalar, but protect against an
        # unexpected compound return value.
        value = value[0]
    return float(value)


def _create_node(node_type, name):
    return cmds.createNode(node_type, name=_unique_name(name))


def _add_owned_node_link(tether_object, node, index):
    cmds.connectAttr(
        node + ".message",
        "{0}.ownedNodes[{1}]".format(tether_object, index),
        force=True
    )


def _add_message_attribute(node, long_name, multi=False):
    kwargs = {
        "longName": long_name,
        "attributeType": "message"
    }
    if multi:
        kwargs["multi"] = True
    cmds.addAttr(node, **kwargs)


# -----------------------------------------------------------------------------
# Tether cleanup
# -----------------------------------------------------------------------------


def _delete_nodes_by_uuid(node_uuids):
    """Delete a tether's math nodes, resolving their current names by UUID."""
    if not node_uuids:
        return

    wanted = set(node_uuids)
    try:
        scene_nodes = cmds.ls(long=True) or []
        scene_uuids = cmds.ls(scene_nodes, uuid=True) or []
        to_delete = []

        for node, node_uuid in zip(scene_nodes, scene_uuids):
            if node_uuid in wanted and cmds.objExists(node):
                to_delete.append(node)

        if to_delete:
            cmds.delete(to_delete)
    except Exception as exc:
        # A cleanup callback should never interrupt Maya's node deletion.
        cmds.warning("Tether cleanup encountered an issue: {0}".format(exc))


def _register_delete_watcher(tether_object, owned_nodes):
    """Delete owned math nodes when the tether holder is deleted.

    Script jobs are session callbacks rather than scene data. The public
    install_tether_delete_watchers() function re-creates them for existing
    tether holders after a scene is opened and the script is sourced.
    """
    try:
        node_uuids = []
        for node in owned_nodes:
            uuids = cmds.ls(node, uuid=True) or []
            if uuids:
                node_uuids.append(uuids[0])

        tether_uuids = cmds.ls(tether_object, uuid=True) or []
        if not tether_uuids:
            return

        tether_uuid = tether_uuids[0]
        if tether_uuid in _DELETE_WATCH_JOBS:
            return

        callback = lambda *args, uuids=tuple(node_uuids): _delete_nodes_by_uuid(uuids)
        job_id = cmds.scriptJob(
            nodeDeleted=[tether_object, callback],
            protected=True
        )
        _DELETE_WATCH_JOBS[tether_uuid] = job_id
    except Exception as exc:
        cmds.warning(
            "Could not install automatic tether cleanup for {0}: {1}".format(
                tether_object, exc
            )
        )


def install_tether_delete_watchers():
    """Re-arm deletion cleanup for tether holders already in the open scene."""
    holders = cmds.ls(type="transform", long=True) or []
    for holder in holders:
        try:
            if not cmds.attributeQuery("isTether", node=holder, exists=True):
                continue
            if not cmds.getAttr(holder + ".isTether"):
                continue

            connected_nodes = cmds.listConnections(
                holder + ".ownedNodes",
                source=True,
                destination=False
            ) or []
            _register_delete_watcher(holder, connected_nodes)
        except Exception:
            # Skip malformed or partially deleted holders and continue.
            continue


def _install_scene_open_watcher():
    """Re-arm per-holder deletion callbacks after opening another scene."""
    global _SCENE_OPEN_JOB
    if _SCENE_OPEN_JOB and cmds.scriptJob(exists=_SCENE_OPEN_JOB):
        return

    try:
        _SCENE_OPEN_JOB = cmds.scriptJob(
            event=["SceneOpened", install_tether_delete_watchers],
            protected=True,
            killWithScene=False
        )
    except Exception:
        _SCENE_OPEN_JOB = None


# -----------------------------------------------------------------------------
# Tether network construction
# -----------------------------------------------------------------------------


def _create_tether_holder(target, tether_type, source_objects, weight_attributes):
    """Create the child transform that stores this tether's editable values."""
    target_leaf = _safe_name(_leaf_name(target))
    holder_name = _unique_name(
        "{0}_{1}Tether".format(target_leaf, tether_type)
    )
    holder = cmds.createNode("transform", name=holder_name, parent=target)

    # Keep the child transform inert and out of the visible viewport.
    for attr in ("translateX", "translateY", "translateZ",
                 "rotateX", "rotateY", "rotateZ",
                 "scaleX", "scaleY", "scaleZ"):
        plug = holder + "." + attr
        try:
            cmds.setAttr(plug, lock=True, keyable=False, channelBox=False)
        except Exception:
            pass

    cmds.setAttr(holder + ".visibility", 0)
    cmds.setAttr(holder + ".visibility", lock=True, keyable=False, channelBox=False)

    cmds.addAttr(holder, longName="isTether", attributeType="bool", defaultValue=True)
    cmds.setAttr(holder + ".isTether", channelBox=False, keyable=False)

    cmds.addAttr(holder, longName="tetherType", dataType="string")
    cmds.setAttr(holder + ".tetherType", tether_type, type="string")
    cmds.setAttr(holder + ".tetherType", channelBox=False, keyable=False)

    _add_message_attribute(holder, "tetherTarget")
    cmds.connectAttr(target + ".message", holder + ".tetherTarget", force=True)

    _add_message_attribute(holder, "tetherSources", multi=True)
    for index, source in enumerate(source_objects):
        cmds.connectAttr(
            source + ".message",
            "{0}.tetherSources[{1}]".format(holder, index),
            force=True
        )

    _add_message_attribute(holder, "ownedNodes", multi=True)

    for source, attr_name in zip(source_objects, weight_attributes):
        cmds.addAttr(
            holder,
            longName=attr_name,
            attributeType="double",
            minValue=0.0,
            defaultValue=1.0,
            keyable=True
        )

    cmds.addAttr(
        holder,
        longName="multiplier",
        attributeType="double",
        defaultValue=1.0,
        keyable=True
    )

    return holder


def _make_weight_attribute_names(source_objects):
    """Create unique influence attribute names based on influencer names."""
    names = []
    used = set()

    for source in source_objects:
        base = "influence_{0}".format(_safe_name(_leaf_name(source)))
        candidate = base
        suffix = 1
        while candidate in used:
            candidate = "{0}_{1}".format(base, suffix)
            suffix += 1
        used.add(candidate)
        names.append(candidate)

    return names


def _build_tether_network(target, source_objects, tether_type,
                          maintain_offset, enabled_axes):
    """Build one weighted tether network and return its holder transform."""
    config = {
        "translation": {
            "channels": ("translateX", "translateY", "translateZ"),
            "short": "translate"
        },
        "rotation": {
            "channels": ("rotateX", "rotateY", "rotateZ"),
            "short": "rotate"
        },
        "scale": {
            "channels": ("scaleX", "scaleY", "scaleZ"),
            "short": "scale"
        }
    }
    type_config = config[tether_type]
    channels = type_config["channels"]
    channel_short = type_config["short"]

    target_leaf = _safe_name(_leaf_name(target))
    prefix = "{0}_{1}Tether".format(target_leaf, tether_type)

    weight_attributes = _make_weight_attribute_names(source_objects)
    holder = _create_tether_holder(
        target,
        tether_type,
        source_objects,
        weight_attributes
    )

    owned_nodes = []

    # Sum of all influence values. This is the normalization denominator.
    weight_sum = _create_node(
        "plusMinusAverage", prefix + "_weightSum_PMA"
    )
    owned_nodes.append(weight_sum)
    cmds.setAttr(weight_sum + ".operation", 1)  # Sum

    # Each source gets a multiplyDivide node. Its output is the source channel
    # multiplied by that source's influence attribute.
    weighted_sum = _create_node(
        "plusMinusAverage", prefix + "_weightedValues_PMA"
    )
    owned_nodes.append(weighted_sum)
    cmds.setAttr(weighted_sum + ".operation", 1)  # Sum

    for index, (source, weight_attr) in enumerate(
            zip(source_objects, weight_attributes)):
        source_label = _safe_name(_leaf_name(source))
        multiply_node = _create_node(
            "multiplyDivide",
            "{0}_{1}_{2}_weight_MD".format(prefix, source_label, index + 1)
        )
        owned_nodes.append(multiply_node)
        cmds.setAttr(multiply_node + ".operation", 1)  # Multiply

        for axis_index, channel in enumerate(channels):
            axis = "XYZ"[axis_index]
            cmds.connectAttr(
                source + "." + channel,
                multiply_node + ".input1" + axis,
                force=True
            )
            cmds.connectAttr(
                holder + "." + weight_attr,
                multiply_node + ".input2" + axis,
                force=True
            )

        cmds.connectAttr(
            multiply_node + ".output",
            "{0}.input3D[{1}]".format(weighted_sum, index),
            force=True
        )
        cmds.connectAttr(
            holder + "." + weight_attr,
            "{0}.input1D[{1}]".format(weight_sum, index),
            force=True
        )

    # Divide the weighted values by the sum of all influences. Each component
    # uses the same denominator, producing a normalized weighted average.
    divide_node = _create_node(
        "multiplyDivide", prefix + "_normalize_MD"
    )
    owned_nodes.append(divide_node)
    cmds.setAttr(divide_node + ".operation", 2)  # Divide
    cmds.connectAttr(weighted_sum + ".output3D", divide_node + ".input1", force=True)
    for axis in "XYZ":
        cmds.connectAttr(weight_sum + ".output1D", divide_node + ".input2" + axis, force=True)

    # Capture the target's original values. These are also the fallback values
    # used when every influence has been set to zero.
    original_values = [_get_scalar(target + "." + channel) for channel in channels]

    # Calculate maintain-offset values from the source values at creation time.
    # The default influence of every source is 1, so this is their simple mean.
    offset_values = [0.0, 0.0, 0.0]
    if maintain_offset:
        for axis_index, channel in enumerate(channels):
            source_values = [
                _get_scalar(source + "." + channel)
                for source in source_objects
            ]
            initial_average = sum(source_values) / float(len(source_values))
            offset_values[axis_index] = original_values[axis_index] - initial_average

    offset_node = _create_node(
        "plusMinusAverage", prefix + "_offset_PMA"
    )
    owned_nodes.append(offset_node)
    cmds.setAttr(offset_node + ".operation", 1)  # Sum
    cmds.connectAttr(divide_node + ".output", offset_node + ".input3D[0]", force=True)
    cmds.setAttr(
        offset_node + ".input3D[1]",
        offset_values[0], offset_values[1], offset_values[2],
        type="double3"
    )

    # Apply the user-adjustable multiplier after the weighted average and
    # maintain offset have been combined.
    multiplier_node = _create_node(
        "multiplyDivide", prefix + "_multiplier_MD"
    )
    owned_nodes.append(multiplier_node)
    cmds.setAttr(multiplier_node + ".operation", 1)  # Multiply
    cmds.connectAttr(offset_node + ".output3D", multiplier_node + ".input1", force=True)
    for axis in "XYZ":
        cmds.connectAttr(holder + ".multiplier", multiplier_node + ".input2" + axis, force=True)

    # The final condition is intentionally after the multiplier. When the
    # total influence is zero, the target returns to its captured original
    # channel value even when the multiplier is not 1.
    for axis_index, axis in enumerate("XYZ"):
        if axis not in enabled_axes:
            continue

        condition_node = _create_node(
            "condition", "{0}_{1}_zeroWeight_COND".format(prefix, axis)
        )
        owned_nodes.append(condition_node)
        cmds.setAttr(condition_node + ".operation", 2)  # Greater Than
        cmds.connectAttr(weight_sum + ".output1D", condition_node + ".firstTerm", force=True)
        cmds.setAttr(condition_node + ".secondTerm", 0.0)
        cmds.connectAttr(
            multiplier_node + ".output" + axis,
            condition_node + ".colorIfTrueR",
            force=True
        )
        cmds.setAttr(
            condition_node + ".colorIfFalseR",
            original_values[axis_index]
        )
        cmds.connectAttr(
            condition_node + ".outColorR",
            target + "." + channels[axis_index],
            force=True
        )

    # Link each generated utility node to the holder so the cleanup callback
    # can identify and delete the complete network.
    for index, node in enumerate(owned_nodes):
        _add_owned_node_link(holder, node, index)

    _register_delete_watcher(holder, owned_nodes)
    return holder


# -----------------------------------------------------------------------------
# Validation and application
# -----------------------------------------------------------------------------


def _validate_target_channels(target, selected_tethers):
    """Prevent accidental disconnection of existing target inputs."""
    channel_map = {
        "translation": ("translateX", "translateY", "translateZ"),
        "rotation": ("rotateX", "rotateY", "rotateZ"),
        "scale": ("scaleX", "scaleY", "scaleZ")
    }

    problems = []
    for tether_type, settings in selected_tethers.items():
        for axis_index, axis in enumerate("XYZ"):
            if axis not in settings["axes"]:
                continue
            plug = target + "." + channel_map[tether_type][axis_index]

            try:
                if cmds.getAttr(plug, lock=True):
                    problems.append("{0} is locked".format(plug))
                    continue
                incoming = cmds.listConnections(
                    plug,
                    source=True,
                    destination=False,
                    plugs=True
                ) or []
                if incoming:
                    problems.append(
                        "{0} already has an incoming connection ({1})".format(
                            plug, ", ".join(incoming)
                        )
                    )
            except Exception as exc:
                problems.append("Could not inspect {0}: {1}".format(plug, exc))

    return problems


def apply_tethers(selected_objects, selected_tethers):
    """Create all requested tethers.

    Args:
        selected_objects: Ordered list of transforms/joints. The last item is
            the target; all earlier items are influencers.
        selected_tethers: Dictionary keyed by translation/rotation/scale. Each
            value has maintain_offset (bool) and axes (set containing X/Y/Z).
    """
    if not selected_tethers:
        cmds.warning("Choose at least one tether type before clicking Apply.")
        return []

    if len(selected_objects) < 2:
        cmds.warning(
            "Select at least two objects: influencers first and the affected object last."
        )
        return []

    for tether_type, settings in selected_tethers.items():
        if not settings.get("axes"):
            cmds.warning(
                "The {0} tether is enabled, but none of its axes are enabled. "
                "Choose at least one of X, Y, or Z.".format(tether_type.title())
            )
            return []

    target = selected_objects[-1]
    source_objects = selected_objects[:-1]

    problems = _validate_target_channels(target, selected_tethers)
    if problems:
        cmds.warning(
            "Cannot create tethers because the affected object's channels "
            "are locked or already connected:\n  - {0}".format(
                "\n  - ".join(problems)
            )
        )
        return []

    created_holders = []
    cmds.undoInfo(openChunk=True, chunkName="Create Tethers")
    try:
        for tether_type, settings in selected_tethers.items():
            holder = _build_tether_network(
                target=target,
                source_objects=source_objects,
                tether_type=tether_type,
                maintain_offset=settings["maintain_offset"],
                enabled_axes=settings["axes"]
            )
            created_holders.append(holder)
    except Exception as exc:
        # Roll back any partially-created network as one undoable operation.
        cmds.undoInfo(closeChunk=True)
        try:
            cmds.undo()
        except Exception:
            pass
        cmds.warning("Tether creation failed and was rolled back: {0}".format(exc))
        return []
    else:
        cmds.undoInfo(closeChunk=True)

    print(
        "Created {0} tether(s) on {1}. Influencers: {2}".format(
            len(created_holders),
            _leaf_name(target),
            ", ".join(_leaf_name(obj) for obj in source_objects)
        )
    )
    return created_holders


# -----------------------------------------------------------------------------
# UI
# -----------------------------------------------------------------------------


def _create_tether_type_ui(parent, tether_type, display_name):
    frame = cmds.frameLayout(
        label=display_name,
        collapsable=True,
        collapse=False,
        marginWidth=8,
        marginHeight=6,
        parent=parent
    )
    cmds.columnLayout(adjustableColumn=True, rowSpacing=5, parent=frame)

    enable_check = cmds.checkBox(
        label="Create {0} Tether".format(display_name),
        value=False
    )
    offset_check = cmds.checkBox(
        label="Maintain Offset",
        value=False
    )

    cmds.rowLayout(
        numberOfColumns=3,
        adjustableColumn=3
    )
    axis_checks = {
        "X": cmds.checkBox(label="X", value=True),
        "Y": cmds.checkBox(label="Y", value=True),
        "Z": cmds.checkBox(label="Z", value=True)
    }
    cmds.setParent("..")

    cmds.setParent("..")
    cmds.setParent(parent)

    _UI[tether_type] = {
        "enable": enable_check,
        "offset": offset_check,
        "axes": axis_checks
    }


def _apply_from_ui(*args):
    selected_tethers = {}

    for tether_type in ("translation", "rotation", "scale"):
        controls = _UI[tether_type]
        if not cmds.checkBox(controls["enable"], query=True, value=True):
            continue

        axes = {
            axis for axis, control in controls["axes"].items()
            if cmds.checkBox(control, query=True, value=True)
        }
        selected_tethers[tether_type] = {
            "maintain_offset": cmds.checkBox(
                controls["offset"], query=True, value=True
            ),
            "axes": axes
        }

    selected_objects = _get_ordered_selection()
    apply_tethers(selected_objects, selected_tethers)


def show_tether_creator():
    """Create and show the Tether Creator window."""
    global _UI
    _UI = {}

    # This must be enabled before the user makes the selection so the last
    # selected object can reliably be treated as the affected object.
    try:
        cmds.selectPref(trackSelectionOrder=True)
    except Exception:
        pass

    install_tether_delete_watchers()
    _install_scene_open_watcher()

    if cmds.window(_WINDOW_NAME, exists=True):
        cmds.deleteUI(_WINDOW_NAME)

    window = cmds.window(
        _WINDOW_NAME,
        title="Tether Creator",
        sizeable=True,
        widthHeight=(360, 430)
    )

    main_column = cmds.columnLayout(
        adjustableColumn=True,
        rowSpacing=8,
        columnAttach=("both", 10)
    )
    cmds.text(
        label="Select influencers first and the affected object last.",
        align="left"
    )
    cmds.text(
        label="Each influencer starts with an influence of 1.",
        align="left"
    )
    cmds.separator(height=8, style="in")

    _create_tether_type_ui(main_column, "translation", "Translation")
    _create_tether_type_ui(main_column, "rotation", "Rotation")
    _create_tether_type_ui(main_column, "scale", "Scale")

    cmds.separator(height=8, style="in")
    cmds.button(
        label="Apply Tethers",
        height=36,
        command=_apply_from_ui
    )
    cmds.text(
        label="Adjust influence and multiplier attributes on each tether child.",
        align="left",
        wordWrap=True
    )

    cmds.showWindow(window)
    return window


# Convenient entry point when sourcing this file in Maya.
show_tether_creator()
