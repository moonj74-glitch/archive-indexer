"""A stand-in for the Anthropic client so tests never call the real API."""
from __future__ import annotations

import json
from types import SimpleNamespace


def usage(inp=1000, out=500):
    return SimpleNamespace(input_tokens=inp, output_tokens=out,
                           cache_creation_input_tokens=0, cache_read_input_tokens=0)


class FakeMessages:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        if a == "REFUSE":
            return SimpleNamespace(content=[], stop_reason="refusal", model=kwargs["model"],
                                   usage=usage(800, 0),
                                   stop_details=SimpleNamespace(category="cyber", explanation=""))
        text = a if isinstance(a, str) else json.dumps(a)
        return SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking=""),
                                        SimpleNamespace(type="text", text=text)],
                               stop_reason="end_turn", model=kwargs["model"], usage=usage())


class FakeClient:
    def __init__(self, *answers):
        self.beta = SimpleNamespace(messages=FakeMessages(answers))
        self.messages = self.beta.messages

    @property
    def calls(self):
        return self.beta.messages.calls


def write_pdf(path, text):
    """Write a one-page PDF holding `text` (enough for pypdf to read back)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs)+1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(bytes(out))
