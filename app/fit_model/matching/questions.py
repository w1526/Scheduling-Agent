"""Small deterministic optional question bank; no LLM dependency or inferred personality."""
QUESTIONS = {
    "LANGUAGE": "您更希望护工用什么语言交流？都可以也行。",
    "INTERACTION_STYLE": "您喜欢话多一点的护工，还是安静一点的？都可以也行。",
    "GENDER": "对男护工、女护工，您有没有特别的要求？",
    "INTEREST": "您是否希望护工与您有共同话题？如果希望，是哪些话题？",
    "SMOKING": "护工本人有吸烟习惯，您介意吗？",
}


# 按当前条件选出仍需询问的偏好问题。供 do_POST 调用。
def select_questions(context):
    if not context.get("necessary_conditions_confirmed") or context.get("stop"):
        return []
    history = context.get("history", [])
    if any(h.get("session_id") == context.get("session_id") and h.get("status") in ("NO_SPECIAL_REQUIREMENTS", "TIRED", "REFUSED", "UNCLEAR", "RECOGNITION_FAILED") for h in history):
        return []
    used = sum(h.get("session_id") == context.get("session_id") for h in history)
    excluded = set(context.get("valid_dimensions", [])) | {
        h["dimension_id"] for h in history if h.get("status") in ("ANSWERED", "NO_PREFERENCE", "REFUSED", "SKIPPED") and h.get("still_valid", True)}
    order = ["LANGUAGE"]
    if context.get("personal_care"): order.append("GENDER")
    if context.get("companionship") or context.get("long_care"): order.append("INTERACTION_STYLE")
    if context.get("long_care"): order.append("SMOKING")
    if context.get("companionship") and context.get("wants_more"): order.append("INTEREST")
    return [{"question_id": d, "version": "1", "text": QUESTIONS[d]} for d in order if d not in excluded][:max(0, 2 - used)]


# 将可明确识别的答复转换为偏好记录。供 do_POST 调用。
def record_answer(dimension, text, source="SELF", reliable=True):
    """Conservative adapter: exact known answers only; ambiguous/negated text stays pending."""
    if dimension not in QUESTIONS:
        raise ValueError("Unknown question")
    result = {"dimension_id": dimension, "raw_answer": text, "source": source, "question_version": "1", "status": "UNCLEAR"}
    if not reliable:
        result["status"] = "RECOGNITION_FAILED"
    elif not text or not text.strip():
        result["status"] = "NOT_ANSWERED"
    elif text.strip(" 。！") in ("没有特别要求", "没什么特别要求"):
        result["status"] = "NO_SPECIAL_REQUIREMENTS"
    elif text.strip(" 。！") in ("都可以", "均可", "无所谓"):
        result["status"] = "NO_PREFERENCE"
    else:
        mapping = {"INTERACTION_STYLE": {"安静一点的": "QUIET", "话多一点的": "TALKATIVE"},
                   "LANGUAGE": {"上海话好一点": "SHANGHAINESE", "普通话": "MANDARIN"}}
        value = mapping.get(dimension, {}).get(text.strip(" 。！"))
        if value:
            result.update(status="ANSWERED", target=value)
    return result
