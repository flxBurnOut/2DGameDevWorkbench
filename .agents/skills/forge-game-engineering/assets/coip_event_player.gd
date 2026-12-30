# Authoritative Godot 4.7 playback controller for COIP dual-track and merged events.
# Implements strict 3-level integer Z-order (Prop z=0 < Inserted z=1 < Actor z=2),
# explicit single-owner clock mode (MANUAL vs AUTO, preventing _process/advance_time
# double-stepping), fractional v1 playback_fps alongside integer v2 base_hz,
# reentrancy-safe signal transitions, and the complete PASS_DUAL_TRACK / FALLBACK_MERGED table.
# Intentionally omits `class_name` (matching character_visual.gd) so multiple
# staged events in distinct res:// namespaces never collide in the global class cache.
extends Node2D

const Z_PROP: int = 0
const Z_INSERTED: int = 1
const Z_ACTOR: int = 2
const TICK_EPS: float = 1e-6

enum State {
	IDLE,
	PLAYING,
	REBOUNDING,
	LATCHED,
	RESTORED,
	COMPLETED,
}

enum ClockMode {
	MANUAL,
	AUTO,
}

signal event_started(verdict: String)
signal slot_changed(slot: int, elapsed_ticks: float)
signal event_interrupted(policy: String, slot: int)
signal rebound_stepped(step_index: int, prop_slot: int)
signal rebound_finished()
signal event_completed(actor_delta: Vector2i)

@export var event_format: String = "coip-dual-track-v2"
@export var verdict: String = "PASS_DUAL_TRACK"
@export var dual_tracks_playable: bool = true
@export var clock_version: int = 1
@export var base_hz: int = 24
@export var playback_fps: float = 0.0
@export var total_ticks: int = 0
@export var hold_ticks: PackedInt32Array = PackedInt32Array()
@export var actor_delta: Vector2i = Vector2i.ZERO
@export var stage_size: Vector2i = Vector2i.ZERO
@export var rebound_step_ticks: int = 2
@export var auto_advance: bool = false:
	set(enabled):
		auto_advance = enabled
		_clock_mode = ClockMode.AUTO if enabled else ClockMode.MANUAL
		set_process(enabled)

var prop_layer: AnimatedSprite2D
var inserted_layer: Node2D
var actor_layer: AnimatedSprite2D
var merged_layer: AnimatedSprite2D

var _state: int = State.IDLE
var _clock_mode: int = ClockMode.MANUAL
var _last_stepped_process_frame: int = -1
var _last_manual_process_frame: int = -1
var _transition_generation: int = 0
var _cumulative_ticks: PackedInt32Array = PackedInt32Array()
var _elapsed_ticks: float = 0.0
var _elapsed_seconds: float = 0.0
var _current_slot: int = 0
var _actor_base_position: Vector2 = Vector2.ZERO
var _actor_delta_apply_count: int = 0
var _prop_display_mode: String = "confirmed"
var _confirmed_prop_id: String = "P_S0"
var _confirmed_prop_texture: Texture2D = null
var _initial_prop_texture: Texture2D = null
var _terminal_prop_texture: Texture2D = null
var _latched_prop_slot: int = -1
var _latched_prop_texture: Texture2D = null
var _rebound_schedule: PackedInt32Array = PackedInt32Array()
var _rebound_step_index: int = -1
var _rebound_elapsed_ticks: float = 0.0
var _rebound_total_ticks: int = 0
var _prop_frames_cloned: bool = false


func _ready() -> void:
	_bind_layers()
	_rebuild_clock_schedule()
	_capture_reference_textures()
	_actor_base_position = actor_layer.position
	_apply_z_order()
	_enter_idle_visuals()
	_clock_mode = ClockMode.AUTO if auto_advance else ClockMode.MANUAL
	_last_stepped_process_frame = -1
	_last_manual_process_frame = -1
	set_process(_clock_mode == ClockMode.AUTO)


func _bind_layers() -> void:
	prop_layer = get_node_or_null("PropLayer") as AnimatedSprite2D
	if prop_layer == null:
		prop_layer = AnimatedSprite2D.new()
		prop_layer.name = "PropLayer"
		prop_layer.centered = false
		prop_layer.texture_filter = CanvasItem.TEXTURE_FILTER_NEAREST
		add_child(prop_layer)

	inserted_layer = get_node_or_null("InsertedLayer") as Node2D
	if inserted_layer == null:
		inserted_layer = Node2D.new()
		inserted_layer.name = "InsertedLayer"
		add_child(inserted_layer)

	actor_layer = get_node_or_null("ActorLayer") as AnimatedSprite2D
	if actor_layer == null:
		actor_layer = AnimatedSprite2D.new()
		actor_layer.name = "ActorLayer"
		actor_layer.centered = false
		actor_layer.texture_filter = CanvasItem.TEXTURE_FILTER_NEAREST
		add_child(actor_layer)

	merged_layer = get_node_or_null("MergedLayer") as AnimatedSprite2D
	if merged_layer == null:
		merged_layer = AnimatedSprite2D.new()
		merged_layer.name = "MergedLayer"
		merged_layer.centered = false
		merged_layer.texture_filter = CanvasItem.TEXTURE_FILTER_NEAREST
		merged_layer.visible = false
		add_child(merged_layer)

	# Child AnimatedSprite2D nodes never run independent timers; this controller
	# is the sole authoritative clock.
	prop_layer.stop()
	actor_layer.stop()
	merged_layer.stop()


func _apply_z_order() -> void:
	prop_layer.z_as_relative = true
	prop_layer.z_index = Z_PROP
	inserted_layer.z_as_relative = true
	inserted_layer.z_index = 0
	for child in inserted_layer.get_children():
		if child is CanvasItem:
			var item: CanvasItem = child as CanvasItem
			item.z_as_relative = true
			item.z_index = Z_INSERTED
	actor_layer.z_as_relative = true
	actor_layer.z_index = Z_ACTOR
	merged_layer.z_as_relative = true
	merged_layer.z_index = Z_PROP


func _rebuild_clock_schedule() -> void:
	var ref_frames: SpriteFrames = null
	if merged_layer != null and merged_layer.sprite_frames != null and merged_layer.sprite_frames.has_animation(&"event"):
		ref_frames = merged_layer.sprite_frames
	elif prop_layer != null and prop_layer.sprite_frames != null and prop_layer.sprite_frames.has_animation(&"event"):
		ref_frames = prop_layer.sprite_frames

	if hold_ticks.is_empty() and ref_frames != null:
		var derived := PackedInt32Array()
		var count: int = ref_frames.get_frame_count(&"event")
		for i in range(count):
			derived.append(maxi(1, int(round(ref_frames.get_frame_duration(&"event", i)))))
		hold_ticks = derived

	if ref_frames != null:
		var ref_speed: float = ref_frames.get_animation_speed(&"event")
		if playback_fps <= 0.0 and ref_speed > 0.0:
			playback_fps = ref_speed
		if event_format == "coip-dual-track-v2" and base_hz <= 0 and ref_speed > 0.0:
			base_hz = maxi(1, int(round(ref_speed)))

	var cumulative := PackedInt32Array()
	var acc: int = 0
	cumulative.append(0)
	for h in hold_ticks:
		acc += maxi(1, int(h))
		cumulative.append(acc)
	_cumulative_ticks = cumulative
	if total_ticks <= 0:
		total_ticks = acc


func _capture_reference_textures() -> void:
	if prop_layer.sprite_frames != null:
		if prop_layer.sprite_frames.has_animation(&"confirmed") and prop_layer.sprite_frames.get_frame_count(&"confirmed") > 0:
			_initial_prop_texture = prop_layer.sprite_frames.get_frame_texture(&"confirmed", 0)
			if _confirmed_prop_texture == null:
				_confirmed_prop_texture = _initial_prop_texture
		if prop_layer.sprite_frames.has_animation(&"terminal") and prop_layer.sprite_frames.get_frame_count(&"terminal") > 0:
			_terminal_prop_texture = prop_layer.sprite_frames.get_frame_texture(&"terminal", 0)


func is_dual_track_active() -> bool:
	return verdict == "PASS_DUAL_TRACK" and dual_tracks_playable


func get_effective_rate_hz() -> float:
	if event_format == "coip-dual-track-v2":
		return float(base_hz) if base_hz > 0 else 0.0
	if playback_fps > 0.0:
		return playback_fps
	return float(base_hz) if base_hz > 0 else 0.0


func get_clock_mode() -> String:
	return "AUTO" if _clock_mode == ClockMode.AUTO else "MANUAL"


func state_name() -> String:
	match _state:
		State.IDLE:
			return "IDLE"
		State.PLAYING:
			return "PLAYING"
		State.REBOUNDING:
			return "REBOUNDING"
		State.LATCHED:
			return "LATCHED"
		State.RESTORED:
			return "RESTORED"
		State.COMPLETED:
			return "COMPLETED"
	return "UNKNOWN"


func get_state() -> int:
	return _state


func get_total_duration_seconds() -> float:
	var rate: float = get_effective_rate_hz()
	if rate <= 0.0:
		return 0.0
	return float(total_ticks) / rate


func get_cumulative_tick_boundaries() -> PackedInt32Array:
	return _cumulative_ticks.duplicate()


func set_auto_advance(enabled: bool) -> void:
	auto_advance = enabled


func set_deterministic_clock(enabled: bool = true) -> void:
	set_auto_advance(not enabled)


func insert_between_layers(node: Node2D) -> Node2D:
	if node == null:
		return null
	if inserted_layer == null:
		_bind_layers()
	if node.get_parent() != null and node.get_parent() != inserted_layer:
		node.get_parent().remove_child(node)
	if node.get_parent() == null:
		inserted_layer.add_child(node)
	node.z_as_relative = true
	node.z_index = Z_INSERTED
	_apply_z_order()
	return node


func clear_inserted_layers() -> void:
	if inserted_layer == null:
		return
	for child in inserted_layer.get_children():
		inserted_layer.remove_child(child)
		child.queue_free()


func set_confirmed_prop_texture(texture: Texture2D, confirmed_id: String = "custom_confirmed") -> void:
	if texture == null:
		return
	_confirmed_prop_texture = texture
	_confirmed_prop_id = confirmed_id
	if _state == State.IDLE or _state == State.RESTORED:
		_show_confirmed_prop()


func commit_terminal_as_confirmed(confirmed_id: String = "P_S1") -> bool:
	if _terminal_prop_texture == null:
		return false
	set_confirmed_prop_texture(_terminal_prop_texture, confirmed_id)
	return true


func _write_confirmed_frame_texture(texture: Texture2D) -> void:
	if prop_layer == null or prop_layer.sprite_frames == null:
		return
	var current := prop_layer.sprite_frames
	if (current.has_animation(&"confirmed") and current.get_frame_count(&"confirmed") > 0
			and current.get_frame_texture(&"confirmed", 0) == texture):
		return
	if not _prop_frames_cloned:
		prop_layer.sprite_frames = prop_layer.sprite_frames.duplicate(true) as SpriteFrames
		_prop_frames_cloned = true
	var sf: SpriteFrames = prop_layer.sprite_frames
	if sf.has_animation(&"confirmed"):
		sf.clear(&"confirmed")
	else:
		sf.add_animation(&"confirmed")
	sf.set_animation_loop(&"confirmed", false)
	sf.set_animation_speed(&"confirmed", 1.0)
	sf.add_frame(&"confirmed", texture, 1.0)


func _show_idle_actor() -> void:
	actor_layer.visible = true
	actor_layer.z_as_relative = true
	actor_layer.z_index = Z_ACTOR
	actor_layer.stop()
	if actor_layer.sprite_frames != null and actor_layer.sprite_frames.has_animation(&"idle"):
		actor_layer.animation = &"idle"
		actor_layer.set_frame_and_progress(0, 0.0)


func _show_confirmed_prop() -> void:
	prop_layer.visible = true
	prop_layer.z_as_relative = true
	prop_layer.z_index = Z_PROP
	prop_layer.stop()
	# Replacing SpriteFrames resets the displayed frame. Defer until leaving the event pose.
	if _confirmed_prop_texture != null:
		_write_confirmed_frame_texture(_confirmed_prop_texture)
	if prop_layer.sprite_frames != null and prop_layer.sprite_frames.has_animation(&"confirmed"):
		prop_layer.animation = &"confirmed"
		prop_layer.set_frame_and_progress(0, 0.0)
	_prop_display_mode = "confirmed"


func _show_terminal_prop() -> void:
	prop_layer.visible = true
	prop_layer.z_as_relative = true
	prop_layer.z_index = Z_PROP
	prop_layer.stop()
	if prop_layer.sprite_frames != null and prop_layer.sprite_frames.has_animation(&"terminal"):
		prop_layer.animation = &"terminal"
		prop_layer.set_frame_and_progress(0, 0.0)
	_prop_display_mode = "terminal"


func _enter_idle_visuals() -> void:
	merged_layer.visible = false
	merged_layer.stop()
	_show_confirmed_prop()
	_show_idle_actor()


func _apply_event_slot_visuals(slot: int) -> void:
	if is_dual_track_active():
		merged_layer.visible = false
		prop_layer.visible = true
		prop_layer.z_index = Z_PROP
		prop_layer.animation = &"event"
		prop_layer.set_frame_and_progress(slot, 0.0)
		_prop_display_mode = "event"

		actor_layer.visible = true
		actor_layer.z_index = Z_ACTOR
		actor_layer.animation = &"event"
		actor_layer.set_frame_and_progress(slot, 0.0)
	else:
		# FALLBACK_MERGED: diagnostic dual tracks stay strictly hidden.
		prop_layer.visible = false
		actor_layer.visible = false
		_prop_display_mode = "hidden"
		merged_layer.visible = true
		merged_layer.z_index = Z_PROP
		merged_layer.animation = &"event"
		merged_layer.set_frame_and_progress(slot, 0.0)


func _slot_for_ticks(ticks: float) -> int:
	var count: int = hold_ticks.size()
	if count <= 0:
		return 0
	var adjusted: float = ticks + TICK_EPS
	for i in range(count):
		if adjusted < float(_cumulative_ticks[i + 1]):
			return i
	return count - 1


func start() -> bool:
	# Retrigger requires returning to IDLE via reset() first.
	if _state != State.IDLE:
		return false
	var rate: float = get_effective_rate_hz()
	if hold_ticks.is_empty() or rate <= 0.0 or total_ticks <= 0:
		return false
	_elapsed_ticks = 0.0
	_elapsed_seconds = 0.0
	_current_slot = 0
	_latched_prop_slot = -1
	_latched_prop_texture = null
	_rebound_schedule = PackedInt32Array()
	_rebound_step_index = -1
	_rebound_elapsed_ticks = 0.0
	_rebound_total_ticks = 0
	_state = State.PLAYING
	_transition_generation += 1
	var gen: int = _transition_generation
	_apply_event_slot_visuals(0)
	event_started.emit(verdict)
	if _transition_generation == gen and _state == State.PLAYING and _current_slot == 0:
		slot_changed.emit(0, 0.0)
	return true


func play_event() -> bool:
	return start()


func reset(reset_confirmed_to_initial: bool = false) -> void:
	_transition_generation += 1
	_state = State.IDLE
	_elapsed_ticks = 0.0
	_elapsed_seconds = 0.0
	_current_slot = 0
	_actor_delta_apply_count = 0
	actor_layer.position = _actor_base_position
	_latched_prop_slot = -1
	_latched_prop_texture = null
	_rebound_schedule = PackedInt32Array()
	_rebound_step_index = -1
	_rebound_elapsed_ticks = 0.0
	_rebound_total_ticks = 0
	_last_stepped_process_frame = -1
	_last_manual_process_frame = -1
	if reset_confirmed_to_initial and _initial_prop_texture != null:
		_confirmed_prop_texture = _initial_prop_texture
		_confirmed_prop_id = "P_S0"
	_enter_idle_visuals()
	set_process(_clock_mode == ClockMode.AUTO)


func _process(delta: float) -> void:
	if _clock_mode != ClockMode.AUTO:
		return
	if _state != State.PLAYING and _state != State.REBOUNDING:
		return
	if _last_manual_process_frame == Engine.get_process_frames():
		return
	_last_stepped_process_frame = Engine.get_process_frames()
	_step_clock(delta)


func advance_time(dt: float) -> bool:
	if is_nan(dt) or is_inf(dt) or dt <= 0.0:
		return false
	# Inactive states are strictly immutable and never change clock ownership.
	if _state != State.PLAYING and _state != State.REBOUNDING:
		return false
	# Explicit clock ownership: reject manual stepping while AUTO clock owns stepping
	# or if _process already stepped during the current engine process frame.
	if _clock_mode != ClockMode.MANUAL:
		return false
	if _last_stepped_process_frame == Engine.get_process_frames():
		return false
	_last_manual_process_frame = Engine.get_process_frames()
	_step_clock(dt)
	return true


func _step_clock(dt: float) -> void:
	if dt <= 0.0:
		return
	var rate: float = get_effective_rate_hz()
	if rate <= 0.0:
		return
	if _state == State.PLAYING:
		_elapsed_ticks += dt * rate
		_elapsed_seconds = _elapsed_ticks / rate
		if _elapsed_ticks + TICK_EPS >= float(total_ticks):
			_complete_naturally()
			return
		var next_slot: int = _slot_for_ticks(_elapsed_ticks)
		if next_slot != _current_slot:
			_current_slot = next_slot
			_apply_event_slot_visuals(_current_slot)
			slot_changed.emit(_current_slot, _elapsed_ticks)
	elif _state == State.REBOUNDING:
		_rebound_elapsed_ticks += dt * rate
		if _rebound_elapsed_ticks + TICK_EPS >= float(_rebound_total_ticks):
			_rebound_elapsed_ticks = float(_rebound_total_ticks)
			_transition_generation += 1
			_state = State.RESTORED
			_show_confirmed_prop()
			_show_idle_actor()
			merged_layer.visible = false
			rebound_finished.emit()
			return
		var step_ticks: int = maxi(1, rebound_step_ticks)
		var next_step: int = clampi(int(floor((_rebound_elapsed_ticks + TICK_EPS) / float(step_ticks))), 0, _rebound_schedule.size() - 1)
		if next_step != _rebound_step_index:
			_rebound_step_index = next_step
			var prop_slot: int = _rebound_schedule[_rebound_step_index]
			prop_layer.visible = true
			prop_layer.animation = &"event"
			prop_layer.set_frame_and_progress(prop_slot, 0.0)
			_prop_display_mode = "rebound"
			rebound_stepped.emit(_rebound_step_index, prop_slot)
	# IDLE, LATCHED, RESTORED, COMPLETED are strictly immutable under clock advancement.


func _complete_naturally() -> void:
	if _state != State.PLAYING:
		return
	var rate: float = get_effective_rate_hz()
	_elapsed_ticks = float(total_ticks)
	_elapsed_seconds = float(total_ticks) / rate if rate > 0.0 else 0.0
	_current_slot = maxi(0, hold_ticks.size() - 1)
	_transition_generation += 1
	_state = State.COMPLETED
	merged_layer.visible = false
	if _actor_delta_apply_count == 0:
		actor_layer.position = _actor_base_position + Vector2(actor_delta)
		_actor_delta_apply_count = 1
	_show_terminal_prop()
	_show_idle_actor()
	event_completed.emit(actor_delta)


func interrupt(policy: String) -> bool:
	if policy != "latch" and policy != "spring_rebound" and policy != "restore_confirmed":
		return false

	if _state == State.PLAYING:
		if is_dual_track_active():
			if policy == "latch":
				var interrupted_slot: int = _current_slot
				_transition_generation += 1
				_state = State.LATCHED
				merged_layer.visible = false
				prop_layer.visible = true
				prop_layer.animation = &"event"
				prop_layer.set_frame_and_progress(interrupted_slot, 0.0)
				_latched_prop_slot = interrupted_slot
				_latched_prop_texture = prop_layer.sprite_frames.get_frame_texture(&"event", interrupted_slot)
				_prop_display_mode = "latched"
				_show_idle_actor()
				event_interrupted.emit(policy, interrupted_slot)
				return true
			if policy == "spring_rebound":
				var interrupted_slot: int = _current_slot
				var schedule := PackedInt32Array()
				if interrupted_slot > 0:
					for s in range(interrupted_slot - 1, -1, -1):
						schedule.append(s)
				else:
					schedule.append(0)
				var first_rebound_slot: int = schedule[0]
				_transition_generation += 1
				var gen: int = _transition_generation
				_rebound_schedule = schedule
				_rebound_step_index = 0
				_rebound_elapsed_ticks = 0.0
				_rebound_total_ticks = _rebound_schedule.size() * maxi(1, rebound_step_ticks)
				_state = State.REBOUNDING
				merged_layer.visible = false
				prop_layer.visible = true
				prop_layer.animation = &"event"
				prop_layer.set_frame_and_progress(first_rebound_slot, 0.0)
				_prop_display_mode = "rebound"
				_show_idle_actor()
				event_interrupted.emit(policy, interrupted_slot)
				if (_transition_generation == gen and _state == State.REBOUNDING
						and _rebound_step_index == 0 and not _rebound_schedule.is_empty()
						and _rebound_schedule[0] == first_rebound_slot):
					rebound_stepped.emit(0, first_rebound_slot)
				return true
			if policy == "restore_confirmed":
				var interrupted_slot: int = _current_slot
				_transition_generation += 1
				_state = State.RESTORED
				merged_layer.visible = false
				_show_confirmed_prop()
				_show_idle_actor()
				event_interrupted.emit(policy, interrupted_slot)
				return true
		else:
			# FALLBACK_MERGED: latch and spring_rebound MUST return false with ZERO state change.
			if policy == "latch" or policy == "spring_rebound":
				return false
			if policy == "restore_confirmed":
				var interrupted_slot: int = _current_slot
				_transition_generation += 1
				_state = State.RESTORED
				merged_layer.visible = false
				_show_confirmed_prop()
				_show_idle_actor()
				event_interrupted.emit(policy, interrupted_slot)
				return true

	elif _state == State.REBOUNDING:
		var rebound_slot: int = _rebound_schedule[clampi(_rebound_step_index, 0, _rebound_schedule.size() - 1)]
		if policy == "latch":
			_transition_generation += 1
			_state = State.LATCHED
			prop_layer.visible = true
			prop_layer.animation = &"event"
			prop_layer.set_frame_and_progress(rebound_slot, 0.0)
			_latched_prop_slot = rebound_slot
			_latched_prop_texture = prop_layer.sprite_frames.get_frame_texture(&"event", rebound_slot)
			_prop_display_mode = "latched"
			_show_idle_actor()
			event_interrupted.emit(policy, rebound_slot)
			return true
		if policy == "restore_confirmed":
			_transition_generation += 1
			_state = State.RESTORED
			_rebound_schedule = PackedInt32Array()
			_rebound_step_index = -1
			_rebound_elapsed_ticks = 0.0
			_rebound_total_ticks = 0
			merged_layer.visible = false
			_show_confirmed_prop()
			_show_idle_actor()
			event_interrupted.emit(policy, rebound_slot)
			return true
		if policy == "spring_rebound":
			# Idempotent no-op during active rebound.
			return false

	# IDLE, LATCHED, RESTORED, COMPLETED: reject with zero state change.
	return false


func latch() -> bool:
	return interrupt("latch")


func spring_rebound() -> bool:
	return interrupt("spring_rebound")


func restore_confirmed() -> bool:
	return interrupt("restore_confirmed")


func get_displayed_prop_texture() -> Texture2D:
	if prop_layer == null or not prop_layer.visible or prop_layer.sprite_frames == null:
		return null
	if not prop_layer.sprite_frames.has_animation(prop_layer.animation):
		return null
	if prop_layer.frame < 0 or prop_layer.frame >= prop_layer.sprite_frames.get_frame_count(prop_layer.animation):
		return null
	return prop_layer.sprite_frames.get_frame_texture(prop_layer.animation, prop_layer.frame)


func get_displayed_actor_texture() -> Texture2D:
	if actor_layer == null or not actor_layer.visible or actor_layer.sprite_frames == null:
		return null
	if not actor_layer.sprite_frames.has_animation(actor_layer.animation):
		return null
	if actor_layer.frame < 0 or actor_layer.frame >= actor_layer.sprite_frames.get_frame_count(actor_layer.animation):
		return null
	return actor_layer.sprite_frames.get_frame_texture(actor_layer.animation, actor_layer.frame)


func get_displayed_merged_texture() -> Texture2D:
	if merged_layer == null or not merged_layer.visible or merged_layer.sprite_frames == null:
		return null
	if not merged_layer.sprite_frames.has_animation(merged_layer.animation):
		return null
	if merged_layer.frame < 0 or merged_layer.frame >= merged_layer.sprite_frames.get_frame_count(merged_layer.animation):
		return null
	return merged_layer.sprite_frames.get_frame_texture(merged_layer.animation, merged_layer.frame)


func get_confirmed_prop_texture() -> Texture2D:
	return _confirmed_prop_texture


func get_prop_terminal_texture() -> Texture2D:
	return _terminal_prop_texture


func get_verification_snapshot() -> Dictionary:
	return {
		"state": state_name(),
		"clock_mode": get_clock_mode(),
		"event_format": event_format,
		"verdict": verdict,
		"dual_tracks_playable": is_dual_track_active(),
		"clock_version": clock_version,
		"base_hz": base_hz,
		"playback_fps": get_effective_rate_hz(),
		"total_ticks": total_ticks,
		"hold_ticks": Array(hold_ticks),
		"elapsed_ticks": snappedf(_elapsed_ticks, 0.000001),
		"elapsed_seconds": snappedf(_elapsed_seconds, 0.000001),
		"current_slot": _current_slot,
		"actor_delta": [actor_delta.x, actor_delta.y],
		"actor_delta_apply_count": _actor_delta_apply_count,
		"actor_position": [actor_layer.position.x, actor_layer.position.y],
		"actor_visible": actor_layer.visible,
		"actor_animation": String(actor_layer.animation),
		"actor_frame": actor_layer.frame,
		"actor_z_index": actor_layer.z_index,
		"prop_visible": prop_layer.visible,
		"prop_animation": String(prop_layer.animation),
		"prop_frame": prop_layer.frame,
		"prop_z_index": prop_layer.z_index,
		"prop_display_mode": _prop_display_mode,
		"confirmed_prop_id": _confirmed_prop_id,
		"latched_prop_slot": _latched_prop_slot,
		"merged_visible": merged_layer.visible,
		"merged_animation": String(merged_layer.animation),
		"merged_frame": merged_layer.frame,
		"merged_z_index": merged_layer.z_index,
		"rebound_step_index": _rebound_step_index,
		"rebound_elapsed_ticks": snappedf(_rebound_elapsed_ticks, 0.000001),
		"rebound_schedule": Array(_rebound_schedule),
		"rebound_step_ticks": rebound_step_ticks,
	}
