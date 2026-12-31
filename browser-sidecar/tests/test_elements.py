from app.elements import compact_elements, truncate_utf8


def test_compact_elements_limits_and_sanitizes():
    raw = [
        {
            "role": "link",
            "name": "  Read   more\n\nabout  this   ",
            "tag": "A",
            "selector": "#read-more",
            "href": "https://example.com/article",
        },
        {
            "role": "button",
            "name": "x" * 300,
            "tag": "button",
            "selector": "js=dangerous()",
        },
        {
            "role": "link",
            "name": "Cred link",
            "tag": "a",
            "selector": "a.cred",
            "href": "https://user:pass@example.com/secret",
        },
        {
            "role": "link",
            "name": "JS href",
            "tag": "a",
            "selector": "a.js",
            "href": "javascript:alert(1)",
        },
        {"role": "button", "name": "", "tag": "button", "selector": ""},
    ]
    raw.extend(
        {"role": "button", "name": f"Btn {i}", "tag": "button", "selector": f"#b{i}"}
        for i in range(40)
    )

    items = compact_elements(raw, limit=30)
    assert len(items) == 30
    assert items[0].name == "Read more about this"
    assert items[0].tag == "a"
    assert items[0].selector == "#read-more"
    assert items[0].href == "https://example.com/article"
    assert len(items[1].name) <= 120
    assert items[1].selector == ""  # unsafe selector stripped
    assert items[2].href is None  # credential URL stripped
    assert items[3].href is None  # javascript: href stripped


def test_truncate_utf8_preserves_multibyte_boundary():
    text = "你好世界" * 10
    out = truncate_utf8(text, 10)
    assert len(out.encode("utf-8")) <= 10
    # Must remain valid UTF-8 and not split a 3-byte CJK character
    assert out == "你好世"
