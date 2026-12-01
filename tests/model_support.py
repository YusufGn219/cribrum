"""Sahte modeller için ortak yardımcı."""

import json


def fill_urgent(reply: str, response_format: dict) -> str:
    """İstem acil yargısı istiyor ve yanıt hiç vermiyorsa hepsine `false` ekler.

    Yargıyı sınamayan testler eski anlamlarını korur. Bozuk yanıt olduğu gibi kalır;
    `urgent` veren yanıta dokunulmaz."""
    wanted = response_format["json_schema"]["schema"]["properties"].get("urgent")
    if wanted is None:
        return reply
    try:
        value = json.loads(reply)
    except ValueError:
        return reply
    if not isinstance(value, dict) or "urgent" in value:
        return reply
    return json.dumps({**value, "urgent": dict.fromkeys(wanted["properties"], False)})
