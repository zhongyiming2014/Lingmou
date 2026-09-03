from flask import Flask, jsonify, request
from openai import OpenAI
import json
import os
import time


app = Flask(__name__)
TIMING_LOG_PATH = os.path.join(os.path.dirname(__file__), "timing.log")

DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-reasoner")
client = (
    OpenAI(
        api_key=DEEPSEEK_API_KEY,
        base_url="https://api.deepseek.com",
        timeout=90.0,
    )
    if DEEPSEEK_API_KEY
    else None
)

DIRECTION_ORDER = ("North", "East", "South", "West")
DIRECTION_VECTORS = {
    "North": (0, 1),
    "East": (1, 0),
    "South": (0, -1),
    "West": (-1, 0),
}

MOVE_FORWARD = "MOVE_FORWARD"
TURN_LEFT = "TURN_LEFT"
TURN_RIGHT = "TURN_RIGHT"
PICK_UP = "PICK_UP"
ALLOWED_ACTIONS = {MOVE_FORWARD, TURN_LEFT, TURN_RIGHT, PICK_UP}


def log_timing(message):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(TIMING_LOG_PATH, "a", encoding="utf-8") as log_file:
            log_file.write(f"{timestamp} {message}\n")
    except OSError as exc:
        print(f"Timing log unavailable: {exc}", flush=True)


def normalize_position(value, field_name):
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        raise ValueError(f"{field_name} must contain two coordinates")

    try:
        return int(round(float(value[0]))), int(round(float(value[1])))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} contains an invalid coordinate") from exc


def normalize_face(value):
    face = str(value).strip().title()
    if face not in DIRECTION_VECTORS:
        raise ValueError(f"robot_face must be one of: {', '.join(DIRECTION_ORDER)}")
    return face


def get_turn_actions(current_face, target_face):
    current_index = DIRECTION_ORDER.index(current_face)
    target_index = DIRECTION_ORDER.index(target_face)
    right_steps = (target_index - current_index) % 4
    left_steps = (current_index - target_index) % 4

    if right_steps <= left_steps:
        return [TURN_RIGHT] * right_steps
    return [TURN_LEFT] * left_steps


def direction_for_delta(axis, delta):
    if axis == "x":
        return "East" if delta > 0 else "West"
    return "North" if delta > 0 else "South"


def build_route(robot_pos, robot_face, crate_pos, stand_pos, pickup_face, axis_order):
    actions = []
    current_x, current_y = robot_pos
    current_face = robot_face

    for axis in axis_order:
        target_coordinate = stand_pos[0] if axis == "x" else stand_pos[1]
        current_coordinate = current_x if axis == "x" else current_y
        delta = target_coordinate - current_coordinate
        if delta == 0:
            continue

        move_face = direction_for_delta(axis, delta)
        actions.extend(get_turn_actions(current_face, move_face))
        current_face = move_face

        step_x, step_y = DIRECTION_VECTORS[move_face]
        for _ in range(abs(delta)):
            current_x += step_x
            current_y += step_y
            if (current_x, current_y) == crate_pos:
                return None
            actions.append(MOVE_FORWARD)

    final_turns = get_turn_actions(current_face, pickup_face)
    actions.extend(final_turns)
    actions.append(PICK_UP)

    turn_count = actions.count(TURN_LEFT) + actions.count(TURN_RIGHT)
    move_count = actions.count(MOVE_FORWARD)
    starts_with_u_turn = (
        len(actions) >= 2
        and actions[0] in (TURN_LEFT, TURN_RIGHT)
        and actions[1] == actions[0]
    )

    # Final turns and initial U-turns are visually expensive, so prefer a route
    # that approaches the crate already facing it when the distance is similar.
    visual_cost = (
        move_count
        + turn_count * 2
        + len(final_turns) * 3
        + (4 if starts_with_u_turn else 0)
    )
    return actions, visual_cost, move_count, turn_count, len(final_turns)


def plan_actions(robot_pos, robot_face, crate_pos):
    robot_pos = normalize_position(robot_pos, "robot_pos")
    crate_pos = normalize_position(crate_pos, "crate_pos")
    robot_face = normalize_face(robot_face)

    crate_x, crate_y = crate_pos
    pickup_positions = (
        ((crate_x, crate_y + 1), "South"),
        ((crate_x + 1, crate_y), "West"),
        ((crate_x, crate_y - 1), "North"),
        ((crate_x - 1, crate_y), "East"),
    )
    axis_orders = (("x", "y"), ("y", "x"))

    candidates = []
    for position_index, (stand_pos, pickup_face) in enumerate(pickup_positions):
        for order_index, axis_order in enumerate(axis_orders):
            route = build_route(
                robot_pos,
                robot_face,
                crate_pos,
                stand_pos,
                pickup_face,
                axis_order,
            )
            if route is None:
                continue

            actions, visual_cost, move_count, turn_count, final_turn_count = route
            score = (
                visual_cost,
                move_count,
                turn_count,
                final_turn_count,
                position_index,
                order_index,
            )
            candidates.append((score, actions))

    if not candidates:
        raise ValueError("No valid route to a neighboring pickup position")

    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def simplify_turn_sequences(actions):
    simplified = []
    index = 0
    while index < len(actions):
        action = actions[index]
        if action not in (TURN_LEFT, TURN_RIGHT):
            simplified.append(action)
            index += 1
            continue

        rotation = 0
        while index < len(actions) and actions[index] in (TURN_LEFT, TURN_RIGHT):
            rotation += 1 if actions[index] == TURN_RIGHT else -1
            index += 1

        rotation %= 4
        if rotation == 1:
            simplified.append(TURN_RIGHT)
        elif rotation == 2:
            simplified.extend((TURN_RIGHT, TURN_RIGHT))
        elif rotation == 3:
            simplified.append(TURN_LEFT)

    return simplified


def parse_ai_actions(content):
    if not content or not isinstance(content, str):
        raise ValueError("AI returned an empty response")

    clean_content = content.replace("```json", "").replace("```", "").strip()
    try:
        parsed = json.loads(clean_content)
    except json.JSONDecodeError:
        start = clean_content.find("[")
        end = clean_content.rfind("]")
        if start < 0 or end <= start:
            raise ValueError("AI response does not contain a JSON action array")
        parsed = json.loads(clean_content[start : end + 1])

    if isinstance(parsed, dict):
        parsed = parsed.get("actions")
    if not isinstance(parsed, list) or not parsed or len(parsed) > 256:
        raise ValueError("AI response must be a non-empty JSON action array")

    actions = []
    for raw_action in parsed:
        if not isinstance(raw_action, str):
            raise ValueError("Every AI action must be a string")
        action = raw_action.strip().upper()
        if action not in ALLOWED_ACTIONS:
            raise ValueError(f"AI returned an unsupported action: {raw_action}")
        actions.append(action)

    return simplify_turn_sequences(actions)


def validate_actions(actions, robot_pos, robot_face, crate_pos):
    if actions[-1] != PICK_UP or actions.count(PICK_UP) != 1:
        raise ValueError("PICK_UP must appear exactly once as the final action")

    current_x, current_y = robot_pos
    face_index = DIRECTION_ORDER.index(robot_face)

    for action in actions:
        if action == TURN_RIGHT:
            face_index = (face_index + 1) % 4
        elif action == TURN_LEFT:
            face_index = (face_index - 1) % 4
        elif action == MOVE_FORWARD:
            step_x, step_y = DIRECTION_VECTORS[DIRECTION_ORDER[face_index]]
            current_x += step_x
            current_y += step_y
            if (current_x, current_y) == crate_pos:
                raise ValueError("Route moves through the target crate")

    if abs(current_x - crate_pos[0]) + abs(current_y - crate_pos[1]) != 1:
        raise ValueError("Robot is not adjacent to the crate before PICK_UP")

    face_x, face_y = DIRECTION_VECTORS[DIRECTION_ORDER[face_index]]
    if (current_x + face_x, current_y + face_y) != crate_pos:
        raise ValueError("Robot is not facing the crate before PICK_UP")


def request_ai_plan(robot_pos, robot_face, crate_pos):
    if client is None:
        raise RuntimeError("DEEPSEEK_API_KEY is not set; AI planning is required")

    reference_actions = plan_actions(robot_pos, robot_face, crate_pos)
    system_prompt = """
You are the AI path and action planner for a warehouse robot on a 2D grid.
You must produce the final executable action sequence. A local reference route is
provided only as a geometric hint; use your own reasoning to decide the final plan.

North is +Y, South is -Y, East is +X, and West is -X.
Available actions: MOVE_FORWARD, TURN_LEFT, TURN_RIGHT, PICK_UP.

Rules:
- PICK_UP must appear exactly once as the final action.
- Before PICK_UP, stand next to the crate and face it.
- Never move through the crate cell.
- Avoid redundant turns and avoid a 180-degree turn followed by another turn.
- Prefer approaching the crate already facing it when practical.
- Output only a JSON string array, without Markdown or explanation.
""".strip()
    user_prompt = json.dumps(
        {
            "robot_pos": list(robot_pos),
            "robot_face": robot_face,
            "target_crate_pos": list(crate_pos),
            "reference_route": reference_actions,
        },
        ensure_ascii=False,
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    model_started = time.perf_counter()
    last_error = None
    for attempt in range(1, 3):
        response = client.chat.completions.create(
            model=DEEPSEEK_MODEL,
            messages=messages,
            stream=False,
            temperature=0.0,
        )
        content = response.choices[0].message.content
        print(f"Raw AI response (attempt {attempt}): {content}", flush=True)

        try:
            actions = parse_ai_actions(content)
            validate_actions(actions, robot_pos, robot_face, crate_pos)
            return actions, time.perf_counter() - model_started, attempt
        except (ValueError, json.JSONDecodeError) as exc:
            last_error = str(exc)
            messages.append({"role": "assistant", "content": content or ""})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"The previous plan failed validation: {last_error}. "
                        "Return a corrected JSON action array only."
                    ),
                }
            )

    raise ValueError(f"AI plan failed validation after two attempts: {last_error}")


@app.route("/health", methods=["GET"])
def health():
    return jsonify(
        {
            "status": "ok",
            "planner": "deepseek-hybrid",
            "model": DEEPSEEK_MODEL,
            "ai_configured": client is not None,
            "port": 8765,
        }
    )


@app.route("/ask_action", methods=["POST"])
def ask_action():
    request_started = time.perf_counter()
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Invalid or empty JSON body"}), 400

    print(f"Received request: {data}", flush=True)

    try:
        robot_pos = normalize_position(data["robot_pos"], "robot_pos")
        robot_face = normalize_face(data["robot_face"])
        crate_pos = normalize_position(data["crate_pos"], "crate_pos")
    except KeyError as exc:
        return jsonify({"error": f"Missing field: {exc.args[0]}"}), 400
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    try:
        actions, model_seconds, attempts = request_ai_plan(
            robot_pos,
            robot_face,
            crate_pos,
        )
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except Exception as exc:
        total_seconds = time.perf_counter() - request_started
        print(f"AI planner error after {total_seconds:.2f}s: {exc}", flush=True)
        log_timing(f"ai_error_after={total_seconds:.2f}, error={exc}")
        return jsonify({"error": str(exc)}), 502

    total_seconds = time.perf_counter() - request_started
    print(f"Validated AI actions: {actions}", flush=True)
    print(
        f"[timing] model_seconds={model_seconds:.2f}, total_seconds={total_seconds:.2f}, attempts={attempts}",
        flush=True,
    )
    log_timing(
        f"model_seconds={model_seconds:.2f}, total_seconds={total_seconds:.2f}, "
        f"attempts={attempts}, model={DEEPSEEK_MODEL}, actions={actions}"
    )
    return jsonify(
        {
            "actions": actions,
            "planner": "deepseek-hybrid",
            "model": DEEPSEEK_MODEL,
            "attempts": attempts,
        }
    )


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8765)
