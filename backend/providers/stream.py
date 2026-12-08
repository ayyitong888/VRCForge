def extract_streaming_json_string_field(raw_json_fragment: str, field_name: str) -> str | None:
    marker = f'"{field_name}"'
    search_from = 0
    colon_index = -1
    while True:
        marker_index = raw_json_fragment.find(marker, search_from)
        if marker_index < 0:
            return None
        cursor = marker_index + len(marker)
        while cursor < len(raw_json_fragment) and raw_json_fragment[cursor].isspace():
            cursor += 1
        if cursor < len(raw_json_fragment) and raw_json_fragment[cursor] == ":":
            colon_index = cursor
            break
        search_from = marker_index + len(marker)
    quote_index = colon_index + 1
    while quote_index < len(raw_json_fragment) and raw_json_fragment[quote_index].isspace():
        quote_index += 1
    if quote_index >= len(raw_json_fragment) or raw_json_fragment[quote_index] != '"':
        return None

    output: list[str] = []
    escaped = False
    for char in raw_json_fragment[quote_index + 1 :]:
        if escaped:
            output.append({"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "/": "/"}.get(char, char))
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == '"':
            break
        output.append(char)
    return "".join(output)


def extract_streaming_dialogue_text(raw_json_fragment: str) -> tuple[str, str]:
    # Only an explicit terminal reply is safe to show while the Provider is
    # still producing planner JSON. A summary may be an unverified plan for a
    # tool call and must stay out of the user-facing streaming answer.
    action = extract_streaming_json_string_field(raw_json_fragment, "action")
    if action != "reply":
        return "", ""
    text = extract_streaming_json_string_field(raw_json_fragment, "reply")
    return ("reply", text) if text else ("", "")


def extract_streaming_reply_text(raw_json_fragment: str) -> str:
    _field_name, text = extract_streaming_dialogue_text(raw_json_fragment)
    return text
