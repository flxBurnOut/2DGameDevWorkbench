extends SceneTree

var failures: Array[String] = []
var clock_only := OS.get_cmdline_user_args().has("--clock-only")

func _initialize() -> void:
	_run.call_deferred()

func check(condition: bool, label: String) -> void:
	if not condition:
		failures.append(label)
		printerr("FAILED: " + label)

func _is_red(c: Color) -> bool:
	return c.r > 0.9 and c.g < 0.1 and c.b < 0.1 and c.a > 0.9

func _is_green(c: Color) -> bool:
	return c.r < 0.1 and c.g > 0.9 and c.b < 0.1 and c.a > 0.9

func _is_blue(c: Color) -> bool:
	return c.r < 0.1 and c.g < 0.1 and c.b > 0.9 and c.a > 0.9

func _is_cyan(c: Color) -> bool:
	return c.r < 0.1 and c.g > 0.9 and c.b > 0.9 and c.a > 0.9

func _is_magenta(c: Color) -> bool:
	return c.r > 0.9 and c.g < 0.1 and c.b > 0.9 and c.a > 0.9

func _make_inserted_green_sprite() -> Sprite2D:
	var img := Image.create(32, 32, false, Image.FORMAT_RGBA8)
	img.fill(Color(0, 0, 0, 0))
	for y in range(6, 26):
		for x in range(6, 26):
			img.set_pixel(x, y, Color(0, 1, 0, 1))
	var tex := ImageTexture.create_from_image(img)
	var sp := Sprite2D.new()
	sp.name = "InsertedOccluder"
	sp.centered = false
	sp.texture_filter = CanvasItem.TEXTURE_FILTER_NEAREST
	sp.texture = tex
	return sp

func _read_subviewport(sv: SubViewport) -> Image:
	await process_frame
	await process_frame
	await process_frame
	if clock_only:
		return null
	var vt := sv.get_texture()
	if vt == null:
		return null
	return vt.get_image()

func _run() -> void:
	var expected_holds: Array[int] = [4, 6, 5, 8, 7, 5, 6, 7]
	var expected_bounds: Array[int] = [0, 4, 10, 15, 23, 30, 35, 41, 48]

	# 1. Verify exact SpriteFrames durations and 2.0s total duration on v2 PASS tracks
	for track_path in [
		"res://Assets/PassEvent/actor_frames.tres",
		"res://Assets/PassEvent/prop_frames.tres",
		"res://Assets/PassEvent/merged_frames.tres",
	]:
		var sf: SpriteFrames = load(track_path) as SpriteFrames
		check(sf != null, "load SpriteFrames: " + track_path)
		if sf == null:
			quit(1)
			return
		check(sf.has_animation(&"event"), track_path + " has event animation")
		check(sf.get_frame_count(&"event") == 8, track_path + " has 8 frames")
		check(not sf.get_animation_loop(&"event"), track_path + " event loop is false")
		check(is_equal_approx(sf.get_animation_speed(&"event"), 24.0), track_path + " speed == 24.0")
		var sum_dur: float = 0.0
		for i in range(8):
			var d: float = sf.get_frame_duration(&"event", i)
			check(is_equal_approx(d, float(expected_holds[i])), "%s frame %d duration == %d (got %f)" % [track_path, i, expected_holds[i], d])
			sum_dur += d
		check(is_equal_approx(sum_dur / sf.get_animation_speed(&"event"), 2.0), track_path + " total duration == 2.0s")

	# 2. Rendered 3-layer pixel overlap verification via real SubViewport framebuffer readback
	var sv := SubViewport.new()
	sv.size = Vector2i(32, 32)
	sv.transparent_bg = true
	sv.render_target_update_mode = SubViewport.UPDATE_ALWAYS
	root.add_child(sv)

	var pass_scene: PackedScene = load("res://Assets/PassEvent/event.tscn") as PackedScene
	check(pass_scene != null, "load PassEvent event.tscn")
	if pass_scene == null:
		quit(1)
		return
	var player: Node2D = pass_scene.instantiate() as Node2D
	sv.add_child(player)
	await process_frame

	var bounds_actual: PackedInt32Array = player.call("get_cumulative_tick_boundaries")
	check(Array(bounds_actual) == expected_bounds, "cumulative tick boundaries match [0,4,10,15,23,30,35,41,48]")
	check(is_equal_approx(float(player.call("get_total_duration_seconds")), 2.0), "player total duration == 2.0s")

	var prop_node: AnimatedSprite2D = player.get_node("PropLayer") as AnimatedSprite2D
	var actor_node: AnimatedSprite2D = player.get_node("ActorLayer") as AnimatedSprite2D
	var merged_node: AnimatedSprite2D = player.get_node("MergedLayer") as AnimatedSprite2D
	check(prop_node.z_index == 0 and actor_node.z_index == 2, "integer Z-order Prop z=0 and Actor z=2")

	var inserted := _make_inserted_green_sprite()
	player.call("insert_between_layers", inserted)
	check(inserted.z_index == 1, "Inserted layer mounted at z=1 (Prop 0 < Inserted 1 < Actor 2)")

	check(bool(player.call("start")), "PASS_DUAL_TRACK start() succeeds from IDLE")
	var fb: Image = await _read_subviewport(sv)
	check(clock_only or (fb != null and not fb.is_empty()), "SubViewport rendered framebuffer image available (real GPU/GL readback)")
	if fb != null and not fb.is_empty():
		var p_prop := fb.get_pixel(4, 4)
		var p_mid := fb.get_pixel(8, 8)
		var p_actor := fb.get_pixel(16, 16)
		check(_is_blue(p_prop), "rendered (4,4) shows Prop BLUE, got %s" % [str(p_prop)])
		check(_is_green(p_mid), "rendered (8,8) shows Inserted GREEN occluding Prop, got %s" % [str(p_mid)])
		check(_is_red(p_actor), "rendered (16,16) shows Actor RED occluding Inserted & Prop, got %s" % [str(p_actor)])

	# Verify _process does NOT double-advance deterministic clock across awaited frames
	var snap_after_frames: Dictionary = player.call("get_verification_snapshot")
	check(is_equal_approx(float(snap_after_frames["elapsed_ticks"]), 0.0), "single authoritative clock does not drift with _process frames")

	# 3. Exact boundary timing + PASS_DUAL_TRACK latch / spring_rebound / rebound interrupts
	player.call("advance_time", 4.0 / 24.0)
	var snap_t4: Dictionary = player.call("get_verification_snapshot")
	check(int(snap_t4["current_slot"]) == 1, "exact boundary tick 4 enters slot 1")

	player.call("advance_time", 11.0 / 24.0)
	var snap_t15: Dictionary = player.call("get_verification_snapshot")
	check(int(snap_t15["current_slot"]) == 3, "exact boundary tick 15 enters slot 3")
	var expected_prop_slot3_tex: Texture2D = prop_node.sprite_frames.get_frame_texture(&"event", 3)

	check(bool(player.call("interrupt", "latch")), "PASS_DUAL_TRACK playing + latch returns true")
	var snap_latched: Dictionary = player.call("get_verification_snapshot")
	check(snap_latched["state"] == "LATCHED", "state becomes LATCHED")
	check(int(snap_latched["latched_prop_slot"]) == 3 and prop_node.frame == 3, "latch freezes prop at slot 3")
	check(player.call("get_displayed_prop_texture") == expected_prop_slot3_tex, "latched prop displays exact slot 3 texture")
	check(actor_node.visible and actor_node.animation == &"idle", "latch restores idle actor")
	check(int(snap_latched["actor_delta_apply_count"]) == 0 and actor_node.position == Vector2.ZERO, "latch does not apply actor_delta")

	# Advancing time or retriggering while LATCHED is a no-op
	player.call("advance_time", 5.0)
	check(not bool(player.call("start")), "retrigger refused while LATCHED (must reset first)")
	check(player.call("get_verification_snapshot") == snap_latched, "LATCHED state immutable under advance_time and start")

	# Reset + spring_rebound + duplicate spring_rebound + latch during rebound
	player.call("reset")
	var snap_reset: Dictionary = player.call("get_verification_snapshot")
	check(snap_reset["state"] == "IDLE" and int(snap_reset["actor_delta_apply_count"]) == 0, "reset returns to IDLE with zero apply count")
	var confirmed_tex: Texture2D = player.call("get_displayed_prop_texture")
	check(confirmed_tex != null and _is_cyan(confirmed_tex.get_image().get_pixel(16, 16)), "reset displays confirmed P_S0 CYAN")

	check(bool(player.call("start")), "start succeeds after reset")
	player.call("advance_time", 23.0 / 24.0)
	check(int(player.call("get_verification_snapshot")["current_slot"]) == 4, "tick 23 enters slot 4")
	check(bool(player.call("interrupt", "spring_rebound")), "PASS_DUAL_TRACK playing + spring_rebound returns true")
	var snap_reb0: Dictionary = player.call("get_verification_snapshot")
	check(snap_reb0["state"] == "REBOUNDING", "state becomes REBOUNDING")
	check(snap_reb0["rebound_schedule"] == [3, 2, 1, 0], "explicit reverse rebound schedule from slot 4")
	check(actor_node.animation == &"idle" and prop_node.frame == 3, "rebound restores idle actor and starts at prop slot 3")
	check(not bool(player.call("interrupt", "spring_rebound")), "duplicate spring_rebound during rebound returns false")
	check(player.call("get_verification_snapshot") == snap_reb0, "duplicate spring_rebound causes zero state mutation")

	player.call("advance_time", 2.0 / 24.0)
	var snap_reb1: Dictionary = player.call("get_verification_snapshot")
	check(int(snap_reb1["rebound_step_index"]) == 1 and prop_node.frame == 2, "rebound advances to step 1 (prop slot 2)")
	check(bool(player.call("interrupt", "latch")), "latch during rebound succeeds")
	var snap_reb_latch: Dictionary = player.call("get_verification_snapshot")
	check(snap_reb_latch["state"] == "LATCHED" and prop_node.frame == 2, "latch during rebound freezes current rebound frame 2")

	# Rebound interrupted by restore_confirmed
	player.call("reset")
	check(bool(player.call("start")), "restart for rebound->restore_confirmed")
	player.call("advance_time", 15.0 / 24.0)
	check(bool(player.call("interrupt", "spring_rebound")), "enter rebound from slot 3")
	player.call("advance_time", 2.0 / 24.0)
	var restored_slots: Array[int] = []
	player.connect("event_interrupted", func(_policy: String, slot: int): restored_slots.append(slot), CONNECT_ONE_SHOT)
	check(bool(player.call("interrupt", "restore_confirmed")), "restore_confirmed during rebound succeeds")
	check(restored_slots == [1], "restore reports the displayed rebound slot, not the original interruption")
	check(player.call("get_verification_snapshot")["state"] == "RESTORED" and prop_node.animation == &"confirmed", "restore_confirmed during rebound restores confirmed prop immediately")

	# Full rebound completion back to P_S0
	player.call("reset")
	check(bool(player.call("start")), "restart for full rebound")
	player.call("advance_time", 10.0 / 24.0)
	check(int(player.call("get_verification_snapshot")["current_slot"]) == 2, "tick 10 enters slot 2")
	check(bool(player.call("interrupt", "spring_rebound")), "spring_rebound from slot 2")
	player.call("advance_time", 10.0 / 24.0)
	var snap_reb_done: Dictionary = player.call("get_verification_snapshot")
	check(snap_reb_done["state"] == "RESTORED" and int(snap_reb_done["actor_delta_apply_count"]) == 0, "full rebound ends RESTORED without actor_delta")

	# 4. Natural completion (with overshoot) + single-apply actor_delta + P_S1 rendered check + immutability
	player.call("clear_inserted_layers")
	player.call("reset")
	check(bool(player.call("start")), "start for natural completion with overshoot")
	player.call("advance_time", 5.0)
	var snap_done: Dictionary = player.call("get_verification_snapshot")
	check(snap_done["state"] == "COMPLETED", "overshoot dt reaches COMPLETED")
	check(int(snap_done["actor_delta_apply_count"]) == 1, "actor_delta applied exactly once")
	check(actor_node.position == Vector2(8, -4), "actor_delta (8, -4) applied to ActorLayer")
	check(actor_node.visible and actor_node.animation == &"idle", "idle actor restored at completion")
	check(prop_node.visible and prop_node.animation == &"terminal", "P_S1 terminal prop persisted at completion")
	check(not merged_node.visible, "merged layer hidden at completion")

	# Post-completion / same-frame interrupt rejection and immutability
	for policy in ["latch", "spring_rebound", "restore_confirmed"]:
		check(not bool(player.call("interrupt", policy)), "post-completion interrupt(%s) returns false" % policy)
	player.call("advance_time", 3.0)
	check(not bool(player.call("start")), "post-completion start() refused without reset")
	check(player.call("get_verification_snapshot") == snap_done, "COMPLETED state and actor_delta_apply_count==1 stay strictly immutable")

	# Actor departure framebuffer check: only P_S1 MAGENTA remains visible
	actor_node.visible = false
	var fb_terminal: Image = await _read_subviewport(sv)
	check(clock_only or (fb_terminal != null and not fb_terminal.is_empty()), "terminal SubViewport framebuffer readback ok")
	if fb_terminal != null and not fb_terminal.is_empty():
		check(_is_magenta(fb_terminal.get_pixel(4, 4)) and _is_magenta(fb_terminal.get_pixel(16, 16)), "after actor departure framebuffer matches P_S1 MAGENTA")
	actor_node.visible = true

	# Consecutive action: committing P_S1 as latest confirmed state, then restore_confirmed restores P_S1
	check(bool(player.call("commit_terminal_as_confirmed", "P_S1_confirmed")), "commit_terminal_as_confirmed succeeds")
	player.call("reset")
	check(bool(player.call("start")), "start consecutive action")
	player.call("advance_time", 10.0 / 24.0)
	check(bool(player.call("interrupt", "restore_confirmed")), "restore_confirmed on consecutive action succeeds")
	var latest_confirmed_tex: Texture2D = player.call("get_displayed_prop_texture")
	check(latest_confirmed_tex != null and _is_magenta(latest_confirmed_tex.get_image().get_pixel(16, 16)), "restore_confirmed restores latest confirmed prop state (P_S1 MAGENTA)")

	# The first confirmation on each instance must preserve the active or frozen pose.
	for policy in ["playing", "latch", "spring_rebound"]:
		var instance := pass_scene.instantiate()
		root.add_child(instance)
		var prop := instance.get_node("PropLayer") as AnimatedSprite2D
		instance.call("start")
		instance.call("advance_time", 23.0 / 24.0)
		if policy != "playing":
			check(instance.call("interrupt", policy), "enter " + policy)
		var pose: Texture2D = instance.call("get_displayed_prop_texture")
		var slot := prop.frame
		check(instance.call("commit_terminal_as_confirmed"), "commit during " + policy)
		check(slot > 0 and prop.frame == slot and instance.call("get_displayed_prop_texture") == pose, "commit preserves pose during " + policy)
		instance.call("reset")
		check(instance.call("get_displayed_prop_texture") == instance.call("get_prop_terminal_texture"), "reset uses new confirmation after " + policy)
		instance.queue_free()

	# 5. FALLBACK_MERGED strict transition table & diagnostic track isolation
	var fb_scene: PackedScene = load("res://Assets/FallbackEvent/event.tscn") as PackedScene
	check(fb_scene != null, "load FallbackEvent event.tscn")
	if fb_scene == null:
		quit(1)
		return
	var fb_actor_sf: SpriteFrames = load("res://Assets/FallbackEvent/actor_frames.tres") as SpriteFrames
	var fb_prop_sf: SpriteFrames = load("res://Assets/FallbackEvent/prop_frames.tres") as SpriteFrames
	var fb_merged_sf: SpriteFrames = load("res://Assets/FallbackEvent/merged_frames.tres") as SpriteFrames
	check(not fb_actor_sf.has_animation(&"event") and not fb_prop_sf.has_animation(&"event"), "FALLBACK_MERGED isolates diagnostic actor/prop tracks from playable SpriteFrames")
	check(fb_merged_sf.has_animation(&"event") and fb_merged_sf.get_frame_count(&"event") == 8, "FALLBACK_MERGED has playable merged event animation")
	for i in range(8):
		check(is_equal_approx(fb_merged_sf.get_frame_duration(&"event", i), float(expected_holds[i])), "FALLBACK_MERGED merged frame %d duration == %d" % [i, expected_holds[i]])

	var fb_player: Node2D = fb_scene.instantiate() as Node2D
	root.add_child(fb_player)
	await process_frame
	var fb_prop_node: AnimatedSprite2D = fb_player.get_node("PropLayer") as AnimatedSprite2D
	var fb_actor_node: AnimatedSprite2D = fb_player.get_node("ActorLayer") as AnimatedSprite2D
	var fb_merged_node: AnimatedSprite2D = fb_player.get_node("MergedLayer") as AnimatedSprite2D

	check(bool(fb_player.call("start")), "FALLBACK_MERGED start() succeeds")
	check(fb_merged_node.visible and not fb_prop_node.visible and not fb_actor_node.visible, "FALLBACK_MERGED playing shows merged and hides diagnostic dual layers")
	fb_player.call("advance_time", 15.0 / 24.0)
	var fb_before_reject: Dictionary = fb_player.call("get_verification_snapshot")
	check(int(fb_before_reject["current_slot"]) == 3 and fb_merged_node.frame == 3, "FALLBACK_MERGED advances to slot 3 at tick 15")

	# CRITICAL H19: FALLBACK_MERGED + latch / spring_rebound MUST return false with ZERO state change
	check(not bool(fb_player.call("interrupt", "latch")), "FALLBACK_MERGED + latch MUST return false")
	check(fb_player.call("get_verification_snapshot") == fb_before_reject, "FALLBACK_MERGED + latch causes ZERO state change")
	check(not bool(fb_player.call("interrupt", "spring_rebound")), "FALLBACK_MERGED + spring_rebound MUST return false")
	check(fb_player.call("get_verification_snapshot") == fb_before_reject, "FALLBACK_MERGED + spring_rebound causes ZERO state change")

	# FALLBACK_MERGED + restore_confirmed -> true, restores P_S0 and keeps diagnostic dual tracks hidden
	check(bool(fb_player.call("interrupt", "restore_confirmed")), "FALLBACK_MERGED + restore_confirmed returns true")
	var fb_restored: Dictionary = fb_player.call("get_verification_snapshot")
	check(fb_restored["state"] == "RESTORED" and not fb_merged_node.visible, "FALLBACK_MERGED restore_confirmed hides merged layer")
	check(fb_prop_node.visible and fb_prop_node.animation == &"confirmed" and fb_actor_node.visible and fb_actor_node.animation == &"idle", "FALLBACK_MERGED restore_confirmed restores P_S0 and idle actor")
	var fb_p0_tex: Texture2D = fb_player.call("get_displayed_prop_texture")
	check(fb_p0_tex != null and _is_cyan(fb_p0_tex.get_image().get_pixel(16, 16)), "FALLBACK_MERGED restored prop is P_S0 CYAN")
	check(int(fb_restored["actor_delta_apply_count"]) == 0, "FALLBACK_MERGED restore_confirmed does not apply actor_delta")

	# FALLBACK_MERGED natural completion -> single-apply actor_delta + P_S1 persistence + immutability
	fb_player.call("reset")
	check(bool(fb_player.call("start")), "FALLBACK_MERGED restart for natural completion")
	fb_player.call("advance_time", 2.0)
	var fb_done: Dictionary = fb_player.call("get_verification_snapshot")
	check(fb_done["state"] == "COMPLETED" and int(fb_done["actor_delta_apply_count"]) == 1, "FALLBACK_MERGED completes with single actor_delta apply")
	check(fb_actor_node.position == Vector2(6, 0), "FALLBACK_MERGED applies actor_delta (6, 0)")
	check(not fb_merged_node.visible and fb_prop_node.visible and fb_prop_node.animation == &"terminal", "FALLBACK_MERGED completion persists P_S1")
	fb_player.call("advance_time", 1.0)
	check(not bool(fb_player.call("interrupt", "restore_confirmed")), "FALLBACK_MERGED post-completion interrupt returns false")
	check(fb_player.call("get_verification_snapshot") == fb_done, "FALLBACK_MERGED post-completion state stays immutable")

	# 6. coip-dual-track-v1 backward compatibility (integer + fractional FPS CR-M10)
	var v1_scene: PackedScene = load("res://Assets/PassEventV1/event.tscn") as PackedScene
	check(v1_scene != null, "load PassEventV1 event.tscn")
	if v1_scene != null:
		var v1_prop_sf: SpriteFrames = load("res://Assets/PassEventV1/prop_frames.tres") as SpriteFrames
		check(is_equal_approx(v1_prop_sf.get_animation_speed(&"event"), 8.0), "v1 event speed == 8.0")
		check(v1_prop_sf.get_frame_count(&"event") == 8, "v1 event has 8 frames")
		for i in range(8):
			check(is_equal_approx(v1_prop_sf.get_frame_duration(&"event", i), 1.0), "v1 frame %d uniform duration == 1.0" % i)
		var v1_player: Node2D = v1_scene.instantiate() as Node2D
		root.add_child(v1_player)
		await process_frame
		check(is_equal_approx(float(v1_player.call("get_total_duration_seconds")), 1.0), "v1 total duration == 1.0s")
		check(bool(v1_player.call("start")), "v1 start() succeeds")
		v1_player.call("advance_time", 1.0)
		var v1_done: Dictionary = v1_player.call("get_verification_snapshot")
		check(v1_done["state"] == "COMPLETED" and int(v1_done["actor_delta_apply_count"]) == 1, "v1 completes cleanly with single actor_delta apply")
		v1_player.queue_free()

	var v1_75_scene: PackedScene = load("res://Assets/PassEventV1_7_5/event.tscn") as PackedScene
	check(v1_75_scene != null, "load PassEventV1_7_5 event.tscn (fractional 7.5 FPS)")
	if v1_75_scene != null:
		var p75: Node2D = v1_75_scene.instantiate() as Node2D
		root.add_child(p75)
		await process_frame
		check(is_equal_approx(float(p75.call("get_total_duration_seconds")), 8.0 / 7.5), "v1 7.5 FPS total duration == 8/7.5s")
		check(bool(p75.call("start")), "v1 7.5 FPS start() succeeds")
		p75.call("advance_time", 1.0)
		check(p75.call("get_verification_snapshot")["state"] == "PLAYING", "v1 7.5 FPS must NOT complete prematurely at 1.0s")
		p75.call("advance_time", 0.1)
		check(p75.call("get_verification_snapshot")["state"] == "COMPLETED", "v1 7.5 FPS completes at 1.0667s")
		p75.queue_free()

	var v1_05_scene: PackedScene = load("res://Assets/PassEventV1_0_5/event.tscn") as PackedScene
	check(v1_05_scene != null, "load PassEventV1_0_5 event.tscn (fractional 0.5 FPS)")
	if v1_05_scene != null:
		var p05: Node2D = v1_05_scene.instantiate() as Node2D
		root.add_child(p05)
		await process_frame
		check(is_equal_approx(float(p05.call("get_total_duration_seconds")), 16.0), "v1 0.5 FPS total duration == 16.0s")
		check(bool(p05.call("start")), "v1 0.5 FPS start() succeeds without 0 Hz crash")
		p05.call("advance_time", 8.0)
		var s05_mid: Dictionary = p05.call("get_verification_snapshot")
		check(s05_mid["state"] == "PLAYING" and int(s05_mid["current_slot"]) == 4, "v1 0.5 FPS midpoint at 8.0s is slot 4")
		p05.call("advance_time", 8.0)
		check(p05.call("get_verification_snapshot")["state"] == "COMPLETED", "v1 0.5 FPS completes at 16.0s")
		p05.queue_free()

	# 7. CR-M9: Reentrant signal handler safety & explicit AUTO vs MANUAL clock ownership
	var reentrant_player: Node2D = pass_scene.instantiate() as Node2D
	root.add_child(reentrant_player)
	await process_frame
	var canceled_steps: Array = []
	reentrant_player.connect("rebound_stepped", func(_idx: int, _slot: int): canceled_steps.append(_idx))
	reentrant_player.connect("event_interrupted", func(pol: String, _slot: int):
		if pol == "spring_rebound":
			reentrant_player.call("restore_confirmed"))
	check(bool(reentrant_player.call("start")), "reentrant test start() succeeds")
	reentrant_player.call("advance_time", 15.0 / 24.0)
	check(bool(reentrant_player.call("interrupt", "spring_rebound")), "reentrant spring_rebound does not crash when handler calls restore_confirmed()")
	check(reentrant_player.call("get_verification_snapshot")["state"] == "RESTORED", "reentrant restore_confirmed leaves state RESTORED")
	check(canceled_steps.is_empty(), "rebound_stepped suppressed when reentrant handler canceled rebound")
	reentrant_player.queue_free()

	var auto_player: Node2D = pass_scene.instantiate() as Node2D
	root.add_child(auto_player)
	await process_frame
	auto_player.call("set_auto_advance", true)
	check(auto_player.call("get_clock_mode") == "AUTO", "auto_advance enables AUTO clock mode")
	check(bool(auto_player.call("start")), "AUTO clock player starts")
	var snap_before_manual_reject: Dictionary = auto_player.call("get_verification_snapshot")
	check(not bool(auto_player.call("advance_time", 0.5)), "advance_time() rejected while AUTO clock owns stepping (zero double-step)")
	check(auto_player.call("get_verification_snapshot") == snap_before_manual_reject, "rejected advance_time() in AUTO mode causes zero mutation")
	await process_frame
	await process_frame
	var snap_auto_progressed: Dictionary = auto_player.call("get_verification_snapshot")
	check(float(snap_auto_progressed["elapsed_ticks"]) > 0.0, "AUTO clock advances via _process")
	auto_player.call("set_deterministic_clock", true)
	auto_player.call("reset")
	check(bool(auto_player.call("start")), "manual mode restart succeeds")
	auto_player.call("advance_time", 5.0)
	auto_player.call("set_auto_advance", true)
	check(not bool(auto_player.call("advance_time", 0.0)), "post-completion advance_time(0) returns false")
	check(auto_player.call("get_clock_mode") == "AUTO", "post-completion advance_time does not alter clock ownership")
	auto_player.call("reset")
	check(auto_player.call("get_clock_mode") == "AUTO", "reset preserves explicit clock ownership")
	auto_player.queue_free()

	var ownership: Node2D = pass_scene.instantiate() as Node2D
	root.add_child(ownership)
	await process_frame
	ownership.call("start")
	check(ownership.call("advance_time", 15.0 / 24.0), "manual step before direct ownership switch")
	ownership.set("auto_advance", true)
	check(ownership.is_processing() and ownership.call("get_clock_mode") == "AUTO", "direct auto setter starts processing")
	ownership.call("_process", 0.25)
	check(is_equal_approx(ownership.call("get_verification_snapshot")["elapsed_ticks"], 15.0), "manual to auto cannot double step")
	await process_frame
	ownership.call("_process", 0.01)
	ownership.set("auto_advance", false)
	check(not ownership.is_processing() and ownership.call("get_clock_mode") == "MANUAL", "direct setter stops processing")
	check(not ownership.call("advance_time", 0.25), "auto to manual cannot double step")
	ownership.call("reset")
	ownership.call("start")
	ownership.call("advance_time", 15.0 / 24.0)
	var rebound_steps: Array = []
	ownership.connect("rebound_stepped", func(idx: int, slot: int): rebound_steps.append([idx, slot]))
	ownership.connect("event_interrupted", func(policy: String, _slot: int):
		if policy == "spring_rebound":
			ownership.call("advance_time", 2.0 / 24.0))
	check(ownership.call("spring_rebound"), "reentrant stepping begins rebound")
	check(rebound_steps == [[1, 1]], "listener advanced rebound, no stale step zero")
	ownership.queue_free()

	# 8. CR-M8: Fresh replay=None real-SAM shared-archive end-to-end event verification
	var sam_scene: PackedScene = load("res://Assets/SamE2EEvent/event.tscn") as PackedScene
	check(sam_scene != null, "load SamE2EEvent event.tscn (real-SAM shared archive)")
	if sam_scene != null:
		var sam_player: Node2D = sam_scene.instantiate() as Node2D
		root.add_child(sam_player)
		await process_frame
		check(is_equal_approx(float(sam_player.call("get_total_duration_seconds")), 1.0), "SamE2EEvent total duration == 1.0s (24 ticks @ 24 Hz)")
		check(bool(sam_player.call("start")), "SamE2EEvent start() succeeds")
		sam_player.call("advance_time", 1.0)
		var sam_done: Dictionary = sam_player.call("get_verification_snapshot")
		check(sam_done["state"] == "COMPLETED" and int(sam_done["actor_delta_apply_count"]) == 1, "SamE2EEvent completes with single actor_delta apply")
		var sam_prop: AnimatedSprite2D = sam_player.get_node("PropLayer") as AnimatedSprite2D
		check(sam_prop.visible and sam_prop.animation == &"terminal", "SamE2EEvent persists independent P_S1 terminal prop")
		sam_player.queue_free()

	fb_player.queue_free()
	sv.queue_free()
	await process_frame
	if failures.is_empty() and clock_only:
		print("COIP_EVENT_CLOCK_OK")
	elif failures.is_empty():
		print("COIP_EVENT_ENGINE_OK: v2_clock=48t@24hz rendered_3layer_fb_ok fallback_strict_ok v1_fractional_ok reentrant_clock_ok sam_e2e_ok")
	quit(0 if failures.is_empty() else 1)
