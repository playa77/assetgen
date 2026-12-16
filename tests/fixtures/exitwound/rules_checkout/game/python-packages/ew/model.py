from pathlib import Path

Path(__file__).with_name("executed.marker").write_text("executed", encoding="utf-8")
raise RuntimeError("rules capture must never execute this source file")

CHARACTER_HEIGHT_CM = {
    "CH-PC": 175, "CH-NI": 169, "CH-IV": 186, "CH-DA": 174, "CH-RH": 161, "CH-MA": 166,
    "CH-TA": 172, "CH-SA": 176, "CH-VO": 192, "CH-KE": 180, "CH-ES": 179, "CH-RO": 177,
}
STAGE_HEIGHT = 1080
STAGE_PX_PER_CM = 9.85
STAGE_CUT_CM = 94.0
HEADS_PER_HEIGHT = 7.5
SPRITE_HEAD_FRACTION = 0.23
