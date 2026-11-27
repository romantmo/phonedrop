"""v2.6: «Заполнить и подписать» через приложение."""

import json
from pathlib import Path

from test_app import pair

FORM = Path(__file__).parent / "fixtures" / "form.pdf"


def test_fill_tool_end_to_end(client, pc, phone):
    pair(pc, phone)
    pdf = ("Анкета.pdf", FORM.read_bytes(), "application/pdf")
    r = phone.post("/api/tools/pdf-fields", files={"files": pdf})
    assert r.status_code == 200, r.text
    res = r.json()["results"][0]
    assert res["name"] == "fields.json"
    fields = json.loads(phone.get(res["url"]).content)["fields"]
    assert {f["name"] for f in fields} == {"name", "agree", "sex", "city"}

    fill = {"items": [{"page": 0, "kind": "text", "x": 0.1, "y": 0.5, "h": 0.02, "text": "Роман"}],
            "fields": {"name": "Иван", "agree": True}}
    r = phone.post("/api/tools/pdf-fill", files={"files": pdf}, data={"fill": json.dumps(fill)})
    assert r.status_code == 200, r.text
    out = r.json()["results"][0]
    assert out["name"] == "Анкета (заполнен).pdf" and out["mime"] == "application/pdf"


def test_fill_tool_checks_inputs(client, pc, phone):
    pair(pc, phone)
    png = ("a.png", b"\x89PNG\r\n\x1a\n" + b"0" * 100, "image/png")
    assert phone.post("/api/tools/pdf-fill", files={"files": png}, data={"fill": "{}"}).status_code == 400
    pdf = ("a.pdf", FORM.read_bytes(), "application/pdf")
    big_sig = ("s.png", b"\x89PNG" + b"0" * (3 * 1024 * 1024), "image/png")
    r = phone.post("/api/tools/pdf-fill", files=[("files", pdf), ("files", big_sig)], data={"fill": "{}"})
    assert r.status_code == 400
    r = phone.post("/api/tools/pdf-fill", files={"files": pdf}, data={"fill": "{}"})
    assert r.status_code == 422   # нечего заполнять — понятная ошибка от конвертера
