#!/usr/bin/env python3
"""Synthetischen, aber realistischen Index für die Entwicklung erzeugen.

Schreibt ``<out>/<collection>.ndjson.gz`` (Index-Format v1, wie vom NAS),
``<out>/previews-<collection>.tar`` (Einträge ``<id>.webp``) und — wenn
``ffmpeg`` im PATH ist — ``<out>/clips-<collection>.tar`` (``<id>.mp4``,
kleine Testbild-Clips; die Index-Zeilen tragen dann ``"v":1``) für zwei
Sammlungen:

- ``mschuett``: ≈13.000 Dateien, Ordner audio/books/device-backups/documents/
  games/saves/lego/memories/notes/work/stein-aber-fein/… + photos/JJJJ/JJJJ-MM
- ``mberger``: ≈400.000 Dateien mit tiefen Bäumen (projects/*/node_modules/…,
  work mit vielen kleinen Dateien); Vorschauen nur als Stichprobe
  (≤ 4 je Ordner), viele Ordner haben also keine.

Alle Namen sind erfunden. Die Vorschaubilder sind zehn kleine, eingebettete
WebP-Bilder (Farbverläufe), mit Chrome-Canvas erzeugt.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import random
import shutil
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone

BLOBS = {
    "sunset": (
        "UklGRjQFAABXRUJQVlA4WAoAAAAgAAAAfwEAHwEASUNDUMgBAAAAAAHIAAAAAAQwAABtbnRyUkdCIFhZWiAH4AABAAEAAAAAAABh"
        "Y3NwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAQAA9tYAAQAAAADTLQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        "AAAAAAAAAAAAAAAAAAAAAAAAAAlkZXNjAAAA8AAAACRyWFlaAAABFAAAABRnWFlaAAABKAAAABRiWFlaAAABPAAAABR3dHB0AAAB"
        "UAAAABRyVFJDAAABZAAAAChnVFJDAAABZAAAAChiVFJDAAABZAAAAChjcHJ0AAABjAAAADxtbHVjAAAAAAAAAAEAAAAMZW5VUwAA"
        "AAgAAAAcAHMAUgBHAEJYWVogAAAAAAAAb6IAADj1AAADkFhZWiAAAAAAAABimQAAt4UAABjaWFlaIAAAAAAAACSgAAAPhAAAts9Y"
        "WVogAAAAAAAA9tYAAQAAAADTLXBhcmEAAAAAAAQAAAACZmYAAPKnAAANWQAAE9AAAApbAAAAAAAAAABtbHVjAAAAAAAAAAEAAAAM"
        "ZW5VUwAAACAAAAAcAEcAbwBvAGcAbABlACAASQBuAGMALgAgADIAMAAxADZWUDggRgMAADAwAJ0BKoABIAE+wWCtUSelpKKiu4gQ"
        "8BgJZ27hdnco5vB/+ofcf/p/arw2MDnA5aTD0U5Rl8Ocq2/JPWcBFo8wd6iFpMOEXdiFpMPRTlGXw1LMw9FOUZfDnKsXgS7kMtJh"
        "4y7IruxC0mHopyjL4c5Vt+SesCWxjlW35J6zgItJd2IWkw9FNzroM/JPWcBFpLuxC0mHopyjI0CuJ6zgItJd2IWkw9FOUZfDU2Mc"
        "kkXYhaTD0U5Rl8Ocq2/JCo7D0U5Rl8Ocq2/JPWcBFpLulxE9ZwEWku7ELQ/gGY4917yj/TzlW35FbjnKtvyT1nARMlMj7QqV7EH/"
        "t0DwMmJDwdh6Kcn44P+chlpMPQ3KICYGlNtPUhpyGvHOVbfPj/SYeinKMvhXh7BOj5hCg75p9UQSUFSMRXtUOStEO3j85tvhVWgA"
        "USiD+QkPxFas/8sRs9W7dt8Kq0ACiVDovFVTmqbxsGD0PyT1nAMC/CY4f3ccP7uOH93HD+7jh/dxw/u44f3ccP7uOH93G9gA/v8V"
        "LUL6stPsvYxhAAGCoAsJff/lMiBmTaIrsblvmdTMbD/PsUT1Nz2xzAiZK172sUTzIPeYWXu6Ve0qUuxD/H2QT3HCZhtemCjEPNtt"
        "kKDFkBCcube/ABImw+iQYmSjSAAPpqDafvIYMhZlDgAH01CFvRyJPXiZEcm+ZI8aV9KHD88GUr6UOH6b0Zvt+iAFRT6bgAAAA5nI"
        "Kf4V4rV4PIAAjZwrsOgZc2AaH8PV/B1OQ+d8tBPIbOuoxPqmQPMtNkbUiNVGewjpTL+0C6o6fCW3ee6CB5ldCLZuu2brtm67Zuu2"
        "bv/cNG9AsWbUfpY0e0A9giamrnlOkkRtG84isCPLWMCKyEpZLRug3huCPycsz98exrrV13x70GIIq6/aWIjG7XWnD9YgAMuz6zYw"
        "BnEQx2O1pmEbfdZ6I7Cs6VOvwIukO8P1jICuGKhZfj3K1WhCS9VUAGwXoSCVtHrmPx8bcYt8bjDRsxz0dYugpcdAuOwlx94cAbF2"
        "3TZLCG61agoRGtQUIjWoKE6Vq/1IgldfxQD98yzWhAvL0YkKYwT0S9/BQok89OFm01AAAAAS7AABoyAAAAAAAAA="
    ),
    "sea": (
        "UklGRqoGAABXRUJQVlA4WAoAAAAgAAAAfwEAHwEASUNDUMgBAAAAAAHIAAAAAAQwAABtbnRyUkdCIFhZWiAH4AABAAEAAAAAAABh"
        "Y3NwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAQAA9tYAAQAAAADTLQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        "AAAAAAAAAAAAAAAAAAAAAAAAAAlkZXNjAAAA8AAAACRyWFlaAAABFAAAABRnWFlaAAABKAAAABRiWFlaAAABPAAAABR3dHB0AAAB"
        "UAAAABRyVFJDAAABZAAAAChnVFJDAAABZAAAAChiVFJDAAABZAAAAChjcHJ0AAABjAAAADxtbHVjAAAAAAAAAAEAAAAMZW5VUwAA"
        "AAgAAAAcAHMAUgBHAEJYWVogAAAAAAAAb6IAADj1AAADkFhZWiAAAAAAAABimQAAt4UAABjaWFlaIAAAAAAAACSgAAAPhAAAts9Y"
        "WVogAAAAAAAA9tYAAQAAAADTLXBhcmEAAAAAAAQAAAACZmYAAPKnAAANWQAAE9AAAApbAAAAAAAAAABtbHVjAAAAAAAAAAEAAAAM"
        "ZW5VUwAAACAAAAAcAEcAbwBvAGcAbABlACAASQBuAGMALgAgADIAMAAxADZWUDggvAQAAFA1AJ0BKoABIAE+wWCpUKelo6Kj2CgI"
        "8BgJZ27hdnckj/QWbRmf+H/xosKP+P0GfP/2PRkwLMfR2tx6BXF+oklnf/bxY4hKAi6UBF0oCLpQEXScSC9DV5UkWHxKTL8pJl+U"
        "ky+i4t2nrvR0F3o6C70dBd6Ogu8eUI1VmS70dBd6Ogu9HQXejoLjAlH5STL8pJl+Uky/KSZflJMkHI4GygIulARdKAi6T/280+py"
        "b5DT3yGnvkNPUnJFWuQyz0VOBGb4x4CcY2hpOwF1HZl04FkGaaNrW3r7xjNNG1rb194xmmja1t7b8oAXo6C70dBd6Ogu9HQXejn9"
        "QmxvkPZgIulARdKAi6ImLpQE5yrkQ5VyIcq5EOVch2zUsm3CNSWsEtNuEaq4EOVch01TLvXBveuDe9cG964MANlBGX4zfGWm3CNV"
        "cAC9DHJOsqvVYFDNRUqnjfLYRiXKxBR5dZSMgJHZeHvhmNmMyDpu2UXLdBXyQfjSA9JdnaBF6XEON439iarAUOP6fzOQnUs46ebx"
        "AQFVKua1wCwPdWsDZIQpKLe/eCf/ghp+5WGk2R7qDbtYGU9ysAD+/x+xuFPaqT9J2BrpGa8A7OHIQACR2Yjx7WUT1MXqcFgLSyAb"
        "Od9JgSDU7tcwYAAA4sMPLN2l7FVVVVVVVVVVVVVVVVfMNXX9zixkAAAAPs3NMQ1+iwGiyyyyyyyyyyyyyyyyzyDb6B7JstgSKKk8"
        "NMieiUuJsk/ZzgKT9nOApQ3zWpVrNvGxSna0rvI0qGEddNfbZohrSugv4TxfHHf2RAAAAAKAFc4LBiP3+ZLnr7/Mlz19/mS56/BD"
        "Qdk0tg4yr0YNCkAiMlWgOdvm2Myh+PsAc5W5VtmR6nfwekw5RzACcTQMUPf2n0NgADs7VHmExbHEkOMXoCueu7zZSnD9bGpadEAA"
        "YO3iqSemETHSNLK1nlF1AO3vg7FN4p7sF1tj/3TB8UPgNx8pOMA3T3fEgs0LfytzqHE4EEAsA4H6opD4ZsxhRbDSSEPDiYwim+KL"
        "Ucdn1F/9d6nmU2bjlnVFDuvjXSr+UZOgc4v/GzT+8wMzCgD8AWpwWz3TaFMBIhFMEi3mBOLSGkonqhSUqNXvujT9wly2bN8TTr6R"
        "nryUUO7gg+ist5qOB4TG3jgquoU3XEFDjPd2SDowLl6szGLWbMCNjAWqfI4pUm+ZNHucEGJ5+MO06L0AmDEeHLeWOw5D/1jifVLI"
        "ofLIpp7cMV8xWTjNvDnMconDVUYO7VM5Ij2kNX5/OfVVZUS4Zz1m/oPgCDXvlWHR8jmw3rd7mkCwMf7x+JlN98t0lxAMalTk2kSv"
        "YTqGBMRSQycIlmALrevQOcM9yaDBdcRSuqY78r8pBfEHK3qSPYfUuyaZnGUrOMRytBigmIh9xhUdKn0IqDB18zmqdtKLMRcpuj+Y"
        "eecoiRaprojmxMbwoqS0ejwN8wgw5/4q3ZDJJ5UQP37kABojo9U37J/4m+YiRat2geJPZZqAXSSAzjW5ZJqnvy5aPcS224qNdpRA"
        "N6mlyOG6e0eCYBca6JbcZkNPR8Ds8Yx8pvvluk+Txhys29eODwS6WJLN9RH5TCUAlOOy+zq4jjQixAAAAAAAAA=="
    ),
    "forest": (
        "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"
        "9WMoOELhzXoZP53NfPiFXlf6kCAAAAA="
    ),
    "mountain": (
        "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"
    ),
    "doc": (
        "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"
    ),
    "night": (
        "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"
    ),
    "bricks": (
        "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"
        "vHM1rDKGaSFxyAwnKH1pwAAAAAAAAAAAAA=="
    ),
    "snow": (
        "UklGRq4EAABXRUJQVlA4WAoAAAAgAAAAfwEAHwEASUNDUMgBAAAAAAHIAAAAAAQwAABtbnRyUkdCIFhZWiAH4AABAAEAAAAAAABh"
        "Y3NwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAQAA9tYAAQAAAADTLQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        "AAAAAAAAAAAAAAAAAAAAAAAAAAlkZXNjAAAA8AAAACRyWFlaAAABFAAAABRnWFlaAAABKAAAABRiWFlaAAABPAAAABR3dHB0AAAB"
        "UAAAABRyVFJDAAABZAAAAChnVFJDAAABZAAAAChiVFJDAAABZAAAAChjcHJ0AAABjAAAADxtbHVjAAAAAAAAAAEAAAAMZW5VUwAA"
        "AAgAAAAcAHMAUgBHAEJYWVogAAAAAAAAb6IAADj1AAADkFhZWiAAAAAAAABimQAAt4UAABjaWFlaIAAAAAAAACSgAAAPhAAAts9Y"
        "WVogAAAAAAAA9tYAAQAAAADTLXBhcmEAAAAAAAQAAAACZmYAAPKnAAANWQAAE9AAAApbAAAAAAAAAABtbHVjAAAAAAAAAAEAAAAM"
        "ZW5VUwAAACAAAAAcAEcAbwBvAGcAbABlACAASQBuAGMALgAgADIAMAAxADZWUDggwAIAAPAqAJ0BKoABIAE+wWCrUaelo6KhNmgQ"
        "8BgJaW7hdgD5fa9AeIBif98v5E1CDKCC/ryUHwzp06dOnTp06dOvyT78/z2/b9+UT65/wVfQrlhTUeOVi36dokhUq0GJNBOPxSz0"
        "12/whRySzT0Ik5JTqeVZqJAnAviz1dfLXNeym5gTMz5bf+ZzBpNmookCcC+LPV18tdJHsaNGi8gtSMDJ2JeczPCl4BneUfArtPEz"
        "puKcz/EFgXlvoITxxaGookCbzU6hqJAihlAjJhaToieqGcS1+qgmYbLNPQiTka5kRJySrLjzvm4P3f36rLj8Us62bNmzROcjdjtZ"
        "LpoDE+5Os1EgTgRnnOlZv4AU4wL4fs/n8/n8/n8/qM9vlrpQXvTUUSBOBfDD/V18tdKC/2aiiQJwI4AmsUegu6nrdoGUACllGulB"
        "f7NRRIE4F8WenY+mu3+EKOSWaehEnJKsuPxSWgAA/v8bwKzmUq4ZS4hWIViFYhWIViFYhXoAl18omCbWgpMp8uKKU+XFFKfLj2Tj"
        "AQGB1YIBKeMTWKIXazjE1ELuFgAu+ZoAKmp/jagGaXdQ2AMXIKBnITAWc1ICFBFh3rmnzIjGuYpQM73xTybH+lsKnA1bdgUder4h"
        "K51rh93Z15WSqL/pFSzxr/5IQlYlzwlVGiAqHBJ7C2ooR0SREeB4zbH1Wg9zolYEywHU7s3S5l2DhED0uNuf1ORV2PKotVROZLp/"
        "Dzon/L+j9M7skfpndmNoFiJdOwqBMAPp/+Cf5gtwuPejUMOKPp/hgb3hb/4+VhhOXFKONhn6yB6wC2ApwAn6K5S1mJp874PQ/tDX"
        "NcedeT/gly2YFECYS6OEVuGxIBElZsQhMAiFYJRXv3L8W5RHLgAGcOAF0TOKVgOLDOtxuRGYsAAAAoUocQBfgy5Tm83m52AG/AAc"
        "BgFAAAAA"
    ),
    "field": (
        "UklGRugHAABXRUJQVlA4WAoAAAAgAAAAfwEAHwEASUNDUMgBAAAAAAHIAAAAAAQwAABtbnRyUkdCIFhZWiAH4AABAAEAAAAAAABh"
        "Y3NwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAQAA9tYAAQAAAADTLQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        "AAAAAAAAAAAAAAAAAAAAAAAAAAlkZXNjAAAA8AAAACRyWFlaAAABFAAAABRnWFlaAAABKAAAABRiWFlaAAABPAAAABR3dHB0AAAB"
        "UAAAABRyVFJDAAABZAAAAChnVFJDAAABZAAAAChiVFJDAAABZAAAAChjcHJ0AAABjAAAADxtbHVjAAAAAAAAAAEAAAAMZW5VUwAA"
        "AAgAAAAcAHMAUgBHAEJYWVogAAAAAAAAb6IAADj1AAADkFhZWiAAAAAAAABimQAAt4UAABjaWFlaIAAAAAAAACSgAAAPhAAAts9Y"
        "WVogAAAAAAAA9tYAAQAAAADTLXBhcmEAAAAAAAQAAAACZmYAAPKnAAANWQAAE9AAAApbAAAAAAAAAABtbHVjAAAAAAAAAAEAAAAM"
        "ZW5VUwAAACAAAAAcAEcAbwBvAGcAbABlACAASQBuAGMALgAgADIAMAAxADZWUDgg+gUAANBVAJ0BKoABIAE+wV6oUKekpCqiEJmx"
        "UBgJaW7hcPjDcHJHaGZfGv9eKwL0i3PXtALRKh9lQICBuriaeO6uJp47q4mnikeHgooSl/eB/2X94H/ZfmfWTCVhqxFYisRWIrEV"
        "iKxFYip+2hHXjrx1468deOvHXjrx1466S5ksOG/mSw4b+ZLDhv47YduTnJzk5yc5OcnOTnJzk5ycNioF3ms/Jp47q4mnjurh/VdA"
        "nyT9J+ftyc5OcnOTnJzk4bFf71B6g9QeLq3qVwnDasRWIrEViKwsT538XKc6OvKUNvKwE/IVuxvUCneAcqkGGxD2tJze7SHK0/tR"
        "18pgj2dZwYPmV9E+HH5MoRqVkQr84X907M3JgJZZz4i2VL/0cOROl/LKKJRmL9wYolZ6FpVTb9OlWfN5qAi14Ws2aJjloDe4tyr/"
        "SzXBcj+Az0u5Ql/465Mmzg869I2bvBURMRrDfuQ2CJA72x8tqiIJCdBb74On8hzWhUcjS13arilsLr/RJ2tXM95dHYzSyEA5gDpf"
        "LFtNlKHZ1arGDhD/MtG0Vfs6rIM8AGMWSecNRkTed7n0Xu9G+Godk80ttA1M0AaqBLXfx+PwRIXVJx7bCYknPhkWt07X+L1S5jh5"
        "Oji+CItGKIcBj89xek77zoN6SUCm4O0zE4ETYlTiltnMTKc0EGbK1z0tFapdJ+bn82dJ0MNIEMfYfDWSzEQLi4rr5j5zGdz2xck2"
        "CZaVcIYRpIrX+1En+7k9/WCKPcZHmr5rgwNVEU3MkgpnGLPcQ56kwqZzPEZqy/VosBppoUxL9ULNvv1RErn3kCrBJnk9sNsYyWqY"
        "jQu2X+OB9r1dB3xud13EZs1ONKi9WZy0Vjo5pQ/753Oipg/7SFsJNt/JM9yETya/gg6ty2pAxkPBX005ZfIZfNkXLCOuEtCAAP78"
        "6+N/w7327mXO2ri96ElIb/6iAAA6/CxEyZOQaRSOhkykC+3ztPQ8MV/EPKvVZp9soHDQkC5BSJ3D0WKEv8gAAAAW/QisS175s43n"
        "LZxvOWzXxvLVPlpuibLTdE2Wm6JstN0TZoVUpOYrOMAAAAtW3PvyGQvU2fJvacTAPBPk3tOJgoZ06eMaj2v2WYlIAAmmMQACHF9a"
        "1VCF4jWq5TFHDQAfplMPKI/nuhotsdUOMw2jwNQhZiSKWEVdoLNTQyGPS1aYUeHAgcVhoOJVq352Wl/dNMiaMrDM3fQwW3LtLzAt"
        "UjtUXF6+e+4cqyHIroFjwN/SMkSKkpFY6QJNI5/pCjQAQcVtgWwodGy7y0lI6mynwjQRBrHO/iEhbYeokXhixEJhQWL15aheTjP3"
        "Tona0aNHiJ25uACR8sP9l5ZOtQnxwBwfNonNJw94CIOEX+JiVd6wT3SOwKDMbtX255oA0Jbxfb1d2CZv348/ybEijhXcm8Wmbd6/"
        "OiKQkHqJaRBaZ+kwpfD7JzV6Dsz85g1QDqEINOK6k9WM/xplnp9lxRA47c0uXW1a2laHOpgpj8OpVJqO5dqqOHtcyhp6CoPm/5pt"
        "990RTAGoznge2tpTBzAGlEdc9vnKwZda1HhO6U2xWS00rIJ9Fa+pGUDYHnB5RRsGN+LB/+whL80vMBIJzUxwzuilYnxRkm1B0VAd"
        "aNdSuSs+MzJaKgFLNUszOCa2PVdUsiFnB3u930Jv7k6XaJRdXxE69Ww5ROxedmFgJEb07GNwG/zG3quDfvk8Z4/4GgaaemokWxBt"
        "gzW/lv9AJWC+mSFD1ufSMv1oL4yGc4xjYO20+3WfZjiw50vd8DalQjCTrRe8JoUOEHBPfxQu8XohdYKeeyb/CDCfpE2EDXy2wbru"
        "O33WXjDXqWJIHFs6DmC8CUnmiyqum0GKhSr0Qe+HSK4bwM0qVJyHRMYQrQq5LT7YqhJIWqQxCn+YUtnn51wCx92/5bia+lmUma7L"
        "hN0I2PipFC5H8SsNnWgm3WtGyC9LNqMlVnSkGt4b/uj1ecAVf9YF5h087e9S70ybzNQ+KHJRrPOhgA4rU+Yd96TzZITNLqvjVNNi"
        "LelCEXFUAA=="
    ),
    "portrait": (
        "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"
    ),
}


def blob(name: str) -> bytes:
    return base64.b64decode(BLOBS[name])


IMG_SCENES = ["sunset", "sea", "forest", "mountain", "night", "snow", "field", "portrait", "bricks"]


def preview_id(r: str, p: str, s: int, m: int) -> str:
    return hashlib.sha1(f"{r}/{p}\0{s}\0{m}".encode()).hexdigest()[:24]


def ts(year: int, month: int = 6, day: int = 15, rnd: random.Random | None = None) -> int:
    base = int(datetime(year, month, min(day, 28), 12, 0, tzinfo=timezone.utc).timestamp())
    return base + (rnd.randint(-36000, 36000) if rnd else 0)


SIZE = {
    "jpg": (600_000, 4_200_000),
    "heic": (700_000, 2_600_000),
    "png": (80_000, 2_500_000),
    "mov": (4_000_000, 240_000_000),
    "mp4": (3_000_000, 210_000_000),
    "mp3": (2_500_000, 9_000_000),
    "m4a": (1_000_000, 60_000_000),
    "pdf": (40_000, 4_000_000),
    "docx": (15_000, 900_000),
    "xlsx": (10_000, 600_000),
    "ods": (10_000, 300_000),
    "txt": (100, 12_000),
    "md": (200, 20_000),
    "epub": (300_000, 6_000_000),
    "zip": (100_000, 300_000_000),
    "exe": (2_000_000, 140_000_000),
    "dmg": (20_000_000, 900_000_000),
    "iso": (600_000_000, 4_700_000_000),
    "lxf": (20_000, 900_000),
    "io": (30_000, 1_200_000),
    "dat": (1_000, 400_000),
    "mca": (4_000, 9_000_000),
    "json": (200, 90_000),
    "js": (200, 60_000),
    "ts": (300, 40_000),
    "py": (300, 30_000),
    "css": (300, 30_000),
    "html": (500, 50_000),
    "db": (20_000, 30_000_000),
    "plist": (500, 40_000),
    "csv": (2_000, 4_000_000),
    "log": (1_000, 4_000_000),
    "psd": (20_000_000, 400_000_000),
    "svg": (2_000, 200_000),
}

NOTES = [
    "Einkaufsliste: Milch, Brot, Tomaten, Kaffee. Nicht vergessen: Geschenk für Samstag besorgen.",
    "Ideen fürs Wochenende\n- Radtour zum See\n- Flohmarkt am Sonntag\n- endlich den Keller aufräumen",
    "Telefonnotiz: Rückruf wegen Termin am Dienstag, 14 Uhr. Unterlagen mitbringen.",
    "Bastelanleitung: zuerst die Grundplatte, dann die Wände Reihe für Reihe aufbauen. Fenster kommen zum Schluss.",
    "Rezept Pfannkuchen: 250 g Mehl, 3 Eier, 500 ml Milch, eine Prise Salz. Teig 20 Minuten ruhen lassen.",
    "Packliste Urlaub: Ladekabel, Sonnencreme, Badesachen, Bücher, Reiseapotheke, Ausweis.",
    "Gedanken zum Shop: Produktfotos neu machen, bessere Beschreibung, Versandkosten prüfen.",
]

EVENTS = [
    "Urlaub Ostsee", "Geburtstag", "Klassenfahrt", "Weihnachten", "Sommerfest", "Skiurlaub", "Konzert",
    "Ausflug Zoo", "Hochzeit", "Einschulung", "Silvester", "Ostern", "Wanderung", "Schulfest",
    "Fahrradtour", "Zelten", "Städtereise", "Kindergeburtstag", "Abschlussfeier", "Herbstferien",
]


def make_clips(n: int = 3) -> list[bytes]:
    """Ein paar kurze Testbild-Clips (H.264/AAC, faststart) — nur mit ffmpeg."""
    ff = shutil.which("ffmpeg")
    if not ff:
        return []
    out = []
    with tempfile.TemporaryDirectory(prefix="tidy-clips-") as tmp:
        for i in range(n):
            path = os.path.join(tmp, f"c{i}.mp4")
            cmd = [
                ff, "-v", "error", "-y",
                "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=30:duration={3 + i}",
                "-f", "lavfi", "-i", f"sine=frequency={330 + 110 * i}:duration={3 + i}",
                "-vf", f"hue=h={i * 110}", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "30",
                "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", "-shortest", path,
            ]
            try:
                subprocess.run(cmd, check=True, timeout=120)
            except (subprocess.SubprocessError, OSError) as e:
                print(f"ffmpeg fehlgeschlagen ({e}) – keine Clips")
                return []
            with open(path, "rb") as fh:
                out.append(fh.read())
    return out


class Gen:
    """Erzeugt Index-Zeilen + Vorschauen für eine Sammlung."""

    def __init__(self, collection: str, seed: int, preview_mode: str, no_preview: tuple[str, ...],
                 clip_data: list[bytes] = (), max_clips: int = 0, icloud_rate: float = 0.0, geo: bool = False):
        self.s = collection
        self.geo = geo  # Orte ergänzen: synthetisches g-Feld (Zeit, Ort, Herkunft) für photos/
        self.icloud_rate = icloud_rate  # Anteil der Foto-Dateien mit iCloud-Status (i)
        self.clip_data = list(clip_data)
        self.max_clips = max_clips if self.clip_data else 0
        self.clips: dict[str, int] = {}
        self.rnd = random.Random(seed)
        self.preview_mode = preview_mode  # "all" or "sample"
        self.no_preview = no_preview
        self.lines: list[str] = []
        self.previews: dict[str, str] = {}
        self.count = 0
        self.bytes = 0
        self.dir_preview_count: dict[str, int] = {}
        self.out = None

    def size(self, ext: str) -> int:
        lo, hi = SIZE.get(ext, (1_000, 2_000_000))
        # log-uniform: viele kleine, wenige große
        import math

        return int(math.exp(self.rnd.uniform(math.log(lo), math.log(hi))))

    def file(self, r: str, p: str, m: int, s: int | None = None, text: str | None = None, clip: bool = False) -> None:
        ext = p.rsplit(".", 1)[-1].lower() if "." in p else ""
        if s is None:
            s = self.size(ext)
        o = {"r": r, "p": p, "s": s, "m": m}
        if ext in ("jpg", "jpeg", "png", "heic", "mov", "mp4", "pdf", "psd", "svg") and s > 0:
            if not any(p.startswith(np) for np in self.no_preview):
                d = p.rsplit("/", 1)[0] if "/" in p else ""
                ok = True
                if self.preview_mode == "sample":
                    n = self.dir_preview_count.get(d, 0)
                    ok = n < 4 and self.rnd.random() < 0.22
                    if ok:
                        self.dir_preview_count[d] = n + 1
                if ok:
                    t = preview_id(r, p, s, m)
                    o["t"] = t
                    if ext in ("mp4", "mov") and self.clip_data and (clip or len(self.clips) < self.max_clips):
                        o["v"] = 1
                        self.clips[t] = int(t[:4], 16) % len(self.clip_data)
                    if ext == "pdf":
                        self.previews[t] = "doc"
                    elif "lego" in p or "bricks" in p:
                        self.previews[t] = "bricks"
                    else:
                        self.previews[t] = IMG_SCENES[int(t[:4], 16) % (len(IMG_SCENES) - 1)]
        if self.icloud_rate and r == "photos" and p.split("/", 1)[0] not in ("private", "originals") and s > 0:
            v = self.rnd.random()
            if v < self.icloud_rate:
                o["i"] = 2 if v < self.icloud_rate * 0.04 else 1
        if self.geo and r == "photos" and p.startswith("photos/") and ext in ("jpg", "jpeg", "heic", "mov", "png") and s > 0:
            o["g"] = self.geo_field(p, m)
        if text is not None:
            o["x"] = text[:400]
        self.out.write((json.dumps(o, ensure_ascii=False) + "\n").encode())
        self.count += 1
        self.bytes += s

    CITIES = [(51.0504, 13.7373), (41.3851, 2.1734), (-33.8688, 151.2093), (48.1372, 11.5755), (40.7128, -74.006),
              (47.0707, 15.4395), (54.3233, 10.1228)]

    def geo_field(self, p: str, m: int) -> dict:
        """Ort je Monat um eine Stadt; Mischung wie im echten Bestand (Kamera, keiner, abgeleitet)."""
        rnd = self.rnd
        month = p.split("/")[2] if p.count("/") >= 3 else ""
        la0, lo0 = self.CITIES[sum(map(ord, month)) % len(self.CITIES)]
        jit = lambda: rnd.uniform(-0.03, 0.03)  # noqa: E731
        g = {"a": m, "z": 3600}
        v = rnd.random()
        if v < 0.55:
            g.update(h="k", la=round(la0 + jit(), 6), lo=round(lo0 + jit(), 6))
        elif v < 0.65:
            g.update(h="a", c="mittel", la=round(la0 + jit(), 6), lo=round(lo0 + jit(), 6))
        elif v < 0.7:
            g.update(h="a", c="hoch", la=round(la0 + jit(), 6), lo=round(lo0 + jit(), 6))
        else:
            g["h"] = "n"
            if rnd.random() < 0.4:
                g["q"] = [round(la0 + jit(), 6), round(lo0 + jit(), 6), rnd.choice([350, 900, 2500, 12000, 80000]), "niedrig"]
            if p.endswith(".png") or rnd.random() < 0.03:
                g["s"] = 1
        return g

    def empty_dir(self, r: str, p: str, m: int) -> None:
        self.out.write((json.dumps({"r": r, "p": p, "d": 1, "m": m}) + "\n").encode())

    def write(self, out_dir: str, roots: list[dict], body, head_extra: dict | None = None) -> None:
        path = os.path.join(out_dir, f"{self.s}.ndjson.gz")
        with gzip.open(path, "wb", compresslevel=5) as gz:
            self.out = gz
            head = {"v": 1, "collection": self.s, "generated": "2026-11-27T10:00:00Z", "roots": roots, **(head_extra or {})}
            gz.write((json.dumps(head, ensure_ascii=False) + "\n").encode())
            body(self)
        tpath = os.path.join(out_dir, f"previews-{self.s}.tar")
        cache = {k: blob(k) for k in BLOBS}
        with tarfile.open(tpath, "w") as tf:
            for pid, scene in self.previews.items():
                data = cache[scene]
                ti = tarfile.TarInfo(f"{pid}.webp")
                ti.size = len(data)
                ti.mtime = 1764237600
                tf.addfile(ti, io.BytesIO(data))
        if self.clips:
            cpath = os.path.join(out_dir, f"clips-{self.s}.tar")
            with tarfile.open(cpath, "w") as tf:
                for cid, v in self.clips.items():
                    data = self.clip_data[v]
                    ti = tarfile.TarInfo(f"{cid}.mp4")
                    ti.size = len(data)
                    ti.mtime = 1764237600
                    tf.addfile(ti, io.BytesIO(data))
        print(f"{self.s}: {self.count} Dateien, {self.bytes / 1e9:.1f} GB, {len(self.previews)} Vorschauen, {len(self.clips)} Clips → {path}")


def photo_year(g: Gen, r: str, base: str, year: int, months=range(1, 13), per_month=(5, 60), sys_chance=0.15):
    rnd = g.rnd
    for mo in months:
        n = rnd.randint(*per_month)
        if n == 0:
            continue
        d = f"{base}/{year}/{year}-{mo:02d}"
        start = rnd.randint(1000, 9000)
        for i in range(n):
            kind = rnd.random()
            if year >= 2018 and kind < 0.45:
                name = f"IMG_{start + i:04d}.HEIC"
            elif kind < 0.9:
                name = f"IMG_{start + i:04d}.JPG"
            elif kind < 0.94:
                name = f"IMG_{start + i:04d}.JPG"
            else:
                name = f"IMG_{start + i:04d}.MOV"
            g.file(r, f"{d}/{name}", ts(year, mo, rnd.randint(1, 28), rnd))
        if rnd.random() < sys_chance:
            g.file(r, f"{d}/Thumbs.db", ts(year, mo, 28, rnd), s=rnd.randint(8_000, 400_000))


def mschuett_body(g: Gen) -> None:
    rnd = g.rnd
    U, F = "users", "photos"
    # audio
    for a in range(40):
        album = f"audio/Musik/Album {a + 1:02d}"
        for t in range(rnd.randint(8, 16)):
            g.file(U, f"{album}/{t + 1:02d} Titel {t + 1}.mp3", ts(2012 + a % 8, 3, 1, rnd))
    for h in range(6):
        for t in range(rnd.randint(20, 40)):
            g.file(U, f"audio/Hörbücher/Hörbuch {h + 1}/Kapitel {t + 1:02d}.m4a", ts(2015, 5, 5, rnd))
    # books
    for b in range(140):
        ext = "epub" if b % 3 else "pdf"
        g.file(U, f"books/{['Romane', 'Sachbücher', 'Schule', 'Comics'][b % 4]}/Buch {b + 1:03d}.{ext}", ts(2013 + b % 10, 1, 1, rnd))
    # device-backups
    for dev, year in (("iPhone 6", 2017), ("iPhone 8", 2019), ("Handy alt", 2014)):
        base = f"device-backups/{dev}"
        for i in range(rnd.randint(500, 900)):
            g.file(U, f"{base}/DCIM/100APPLE/IMG_{i:04d}.JPG", ts(year, 1 + i % 12, 10, rnd))
        for i in range(60):
            g.file(U, f"{base}/Backup/Manifest-{i:03d}.plist", ts(year, 6, 1, rnd))
        for i in range(25):
            g.file(U, f"{base}/Backup/Daten-{i:03d}.db", ts(year, 6, 1, rnd))
    # documents
    for y in range(2016, 2026):
        for mo in range(1, 13):
            g.file(U, f"documents/finance/bank-statements/{y}/Kontoauszug_{y}-{mo:02d}.pdf", ts(y, mo, 3, rnd))
    for i in range(40):
        g.file(U, f"documents/health/Befund_{i + 1:02d}.pdf", ts(2018 + i % 7, 4, 4, rnd))
    for i in range(30):
        g.file(U, f"documents/Versicherung/Police_{i + 1:02d}.pdf", ts(2017 + i % 8, 2, 2, rnd))
    for i in range(120):
        g.file(U, f"documents/Schule/Klasse {5 + i % 8}/Arbeitsblatt {i + 1:03d}.{['pdf', 'docx'][i % 2]}", ts(2010 + i % 8, 9, 9, rnd))
    for i in range(20):
        g.file(U, f"documents/Verträge/Vertrag_{i + 1:02d}.pdf", ts(2019, 7, 7, rnd))
    g.file(U, "documents/Lebenslauf.docx", ts(2024, 3, 3, rnd))
    g.file(U, "documents/Steuer/setup_elster.exe", ts(2021, 3, 3, rnd))
    # games (Spielstände)
    for w in range(5):
        base = f"games/Minecraft/saves/Welt {w + 1}"
        g.file(U, f"{base}/level.dat", ts(2016 + w, 8, 8, rnd))
        for i in range(rnd.randint(150, 260)):
            g.file(U, f"{base}/region/r.{i % 16}.{i // 16}.mca", ts(2016 + w, 8, 8, rnd))
        for i in range(30):
            g.file(U, f"{base}/playerdata/spieler-{i:02d}.dat", ts(2016 + w, 8, 8, rnd))
    for i in range(80):
        g.file(U, f"games/Screenshots/Screenshot_{i:03d}.png", ts(2019, 1 + i % 12, 5, rnd))
    g.empty_dir(U, "games/leer", ts(2020, 1, 1))
    g.file(U, "games/Installer/Spiel-Setup.exe", ts(2018, 5, 5, rnd))
    g.file(U, "games/Installer/Launcher.dmg", ts(2020, 5, 5, rnd))
    # saves
    for i in range(160):
        g.file(U, f"saves/Spielstand {i // 20 + 1}/slot{i % 20:02d}.sav", ts(2017, 6, 6, rnd))
    # lego
    for i in range(180):
        g.file(U, f"lego/Modelle/Modell {i + 1:03d}.{['lxf', 'io'][i % 2]}", ts(2015 + i % 9, 1, 1, rnd))
    for i in range(90):
        g.file(U, f"lego/Anleitungen/Anleitung {i + 1:03d}.pdf", ts(2016 + i % 6, 1, 1, rnd))
    for i in range(70):
        g.file(U, f"lego/Fotos bricks/Bau_{i + 1:03d}.jpg", ts(2018, 1 + i % 12, 1, rnd))
    # memories
    for y in range(2012, 2021):
        for e in rnd.sample(EVENTS, 5):
            base = f"memories/{y}/{e}"
            for i in range(rnd.randint(20, 90)):
                ext = "mp4" if rnd.random() < 0.04 else "jpg"
                g.file(U, f"{base}/{e.split()[0]}_{i + 1:03d}.{ext}", ts(y, rnd.randint(1, 12), 10, rnd))
            if rnd.random() < 0.3:
                g.file(U, f"{base}/desktop.ini", ts(y, 6, 6, rnd), s=rnd.randint(100, 400))
    # ein Ordner nur mit Handyvideos (ergibt einen Video-Stapel)
    for i in range(12):
        g.file(U, f"memories/2019/Sommerclips/Clip_{i + 1:02d}.mp4", ts(2019, 7, 1 + i, rnd), s=rnd.randint(20_000_000, 90_000_000), clip=True)
    # notes
    for i in range(140):
        ext = ["txt", "md", "docx", "ods"][i % 4]
        txt = NOTES[i % len(NOTES)] if ext in ("txt", "md") else None
        g.file(U, f"notes/Notiz {i + 1:03d}.{ext}", ts(2016 + i % 9, 1 + i % 12, 2, rnd), text=txt)
    g.file(U, "notes/leer.txt", ts(2022, 2, 2), s=0)
    # work
    w = "work/stein-aber-fein"
    for n in ("Businessplan.pdf", "Gewerbeanmeldung.pdf", "Logo-Entwurf.psd", "Kalkulation.xlsx", "Ideen.md"):
        g.file(U, f"{w}/founding/{n}", ts(2022, 3, 3, rnd), text=NOTES[6] if n.endswith(".md") else None)
    for i in range(320):
        g.file(U, f"{w}/shipping/Versandlabel_{i + 1:04d}.pdf", ts(2023, 1 + i % 12, 1, rnd))
    for i in range(260):
        g.file(U, f"{w}/invoices/Rechnung_2023-{i + 1:04d}.pdf", ts(2023, 1 + i % 12, 1, rnd))
    for i in range(240):
        g.file(U, f"{w}/orders/Bestellung_{i + 1:04d}.pdf", ts(2023, 1 + i % 12, 1, rnd))
    for i in range(210):
        g.file(U, f"{w}/screenshots/Bildschirmfoto {2023 + i // 120}-{1 + i % 12:02d}-{1 + i % 28:02d} um {10 + i % 9}.{i % 60:02d}.png", ts(2023 + i // 120, 1 + i % 12, 1, rnd))
    for i in range(180):
        g.file(U, f"{w}/product-photos/Produkt_{i + 1:03d}.jpg", ts(2023, 1 + i % 12, 1, rnd))
        if i % 9 == 0:
            g.file(U, f"{w}/product-photos/roh/Produkt_{i + 1:03d}.jpg", ts(2023, 1 + i % 12, 1, rnd), s=None)
    for i in range(120):
        g.file(U, f"{w}/social-media/Post_{i + 1:03d}.png", ts(2024, 1 + i % 12, 1, rnd))
    g.file(U, f"{w}/Produktvideo final.mov", ts(2024, 5, 5, rnd), s=1_840_000_000)
    for i in range(60):
        g.file(U, f"work/Praktikum/Bericht_{i + 1:02d}.{['docx', 'pdf', 'xlsx'][i % 3]}", ts(2021, 1 + i % 12, 1, rnd))
    # Code-Projekte (nie Teil von Vorschlägen: Repo als Ganzes entscheiden)
    py = "projects/python-spiel"
    g.file(U, f"{py}/pyproject.toml", ts(2024, 2, 2, rnd), s=640)
    g.file(U, f"{py}/.gitignore", ts(2024, 2, 2, rnd), s=0)
    g.file(U, f"{py}/README.md", ts(2024, 2, 2, rnd), s=0)
    g.file(U, f"{py}/.git/HEAD", ts(2024, 2, 2, rnd), s=23)
    for i in range(30):
        g.file(U, f"{py}/.git/objects/{i:02x}/{i:038x}", ts(2024, 2, 2, rnd), s=rnd.randint(200, 9000))
    for mod in ("spiel", "spiel/figuren", "spiel/level", "tests"):
        g.file(U, f"{py}/{mod}/__init__.py", ts(2024, 2, 3, rnd), s=0)
    for n in ("main.py", "figuren/held.py", "figuren/gegner.py", "level/karte.py"):
        g.file(U, f"{py}/spiel/{n}", ts(2024, 2, 3, rnd), s=rnd.randint(400, 9000))
    g.file(U, f"{py}/spiel/level/leer.txt", ts(2024, 2, 3, rnd), s=0)
    web = "projects/webseite"
    g.file(U, f"{web}/package.json", ts(2024, 4, 4, rnd), s=900)
    for pkg in ("left-pad", "kleur", "ms"):
        for n in ("index.js", "package.json", "LICENSE"):
            g.file(U, f"{web}/node_modules/{pkg}/{n}", ts(2024, 4, 4, rnd), s=1200 if n != "LICENSE" else 1077)
    # secrets (keine Vorschau)
    for n in ("Passwörter.kdbx", "Schlüssel.txt", "Wiederherstellungscodes.pdf", "PIN-Liste.ods"):
        g.file(U, f"secrets/{n}", ts(2023, 1, 1, rnd), s=rnd.randint(1_000, 80_000))
    # downloads: Installer, Archive, Systemkram, Duplikate
    for n in ("ChromeSetup.exe", "VLC-Installer.exe", "Zoom.pkg", "Treiber.msi", "Ubuntu.iso", "Spiel-Setup.exe", "OfficeSetup.exe"):
        g.file(U, f"downloads/{n}", ts(2020, 5, 5, rnd))
    for i in range(40):
        g.file(U, f"downloads/Archiv_{i + 1:02d}.zip", ts(2019, 1 + i % 12, 1, rnd))
    for i in range(25):
        g.file(U, f"downloads/~$Dokument_{i + 1:02d}.docx", ts(2019, 1 + i % 12, 1, rnd), s=162)
    g.file(U, "downloads/.DS_Store", ts(2021, 1, 1), s=6148)
    g.file(U, "downloads/Thumbs.db", ts(2021, 1, 1), s=12_288)
    for i in range(30):  # Duplikate von Produktfotos (gleicher Name + Größe)
        g.file(U, f"downloads/Kopie/Produkt_{i + 1:03d}.jpg", ts(2023, 3, 1, rnd), s=2_000_000 + i)
        g.file(U, f"downloads/Kopie alt/Produkt_{i + 1:03d}.jpg", ts(2023, 3, 1, rnd), s=2_000_000 + i)
    g.empty_dir(U, "Neuer Ordner", ts(2021, 4, 4))
    g.empty_dir(U, "downloads/Neuer Ordner (2)", ts(2021, 4, 4))
    g.file(U, "Unbenannt.txt", ts(2022, 1, 1), s=0)
    g.file(U, "Liste.xlsx", ts(2022, 1, 1))
    # Fotos
    for y in range(2012, 2027):
        photo_year(g, F, "photos", y, months=range(1, 13 if y < 2026 else 12), per_month=(4, 30))
    # ein großer Handy-Import in EINEM Ordner (Finder mit 6.000 Dateien)
    for i in range(6000):
        g.file(F, f"Import Handy/IMG_{i:05d}.JPG", ts(2021, 1 + i % 12, 1 + i % 28, rnd))


def mberger_body(g: Gen) -> None:
    rnd = g.rnd
    U, F = "users", "photos"
    pkg_names = [f"paket-{i:03d}" for i in range(260)]
    pkg_files = {}
    for p in pkg_names:  # feste „Versionen“: gleiche Namen + Größen → echte Duplikate
        files = []
        for j in range(rnd.randint(6, 40)):
            sub = ["", "lib/", "dist/", "src/", "lib/util/"][j % 5]
            ext = ["js", "js", "ts", "json", "md", "css"][j % 6]
            files.append((f"{sub}datei{j:02d}.{ext}", rnd.randint(200, 60_000)))
        files.append(("package.json", rnd.randint(500, 3000)))
        pkg_files[p] = files
    # projects: node_modules-artige Tiefe (≈77k)
    for pr in range(56):
        base = f"projects/projekt-{pr:02d}"
        y = 2016 + pr % 10
        for j in range(rnd.randint(30, 120)):
            g.file(U, f"{base}/src/{['app', 'lib', 'components', 'utils'][j % 4]}/modul{j:03d}.{['ts', 'js', 'py', 'css'][j % 4]}", ts(y, 1 + j % 12, 1, rnd))
        g.file(U, f"{base}/README.md", ts(y, 1, 1, rnd), text="Projektnotizen: Aufbau, Start mit npm run dev, offene Punkte stehen unten.")
        for p in rnd.sample(pkg_names, rnd.randint(25, 60)):
            for fn, sz in pkg_files[p]:
                g.file(U, f"{base}/node_modules/{p}/{fn}", ts(y, 6, 1), s=sz)
            if rnd.random() < 0.3:
                q = rnd.choice(pkg_names)
                for fn, sz in pkg_files[q][:12]:
                    g.file(U, f"{base}/node_modules/{p}/node_modules/{q}/{fn}", ts(y, 6, 1), s=sz)
        g.empty_dir(U, f"{base}/build", ts(y, 6, 1))
    # work: viele kleine Dateien (≈138k)
    for cu in range(80):
        base = f"work/Kunde {cu + 1:02d}"
        y = 2014 + cu % 12
        for pj in range(rnd.randint(3, 9)):
            pb = f"{base}/Projekt {pj + 1}"
            for k in range(rnd.randint(40, 420)):
                sub = ["Angebote", "Protokolle", "Entwürfe", "Daten/Export", "Daten/Rohdaten", "Berichte", "Bilder"][k % 7]
                ext = {"Angebote": "pdf", "Protokolle": "docx", "Entwürfe": "png", "Daten/Export": "csv", "Daten/Rohdaten": "json", "Berichte": "pdf", "Bilder": "jpg"}[sub]
                g.file(U, f"{pb}/{sub}/{y + k % 4}/{sub.split('/')[-1]}_{k:04d}.{ext}", ts(y + k % 4, 1 + k % 12, 1 + k % 27, rnd))
            if rnd.random() < 0.4:
                g.file(U, f"{pb}/Thumbs.db", ts(y, 1, 1), s=rnd.randint(8_000, 200_000))
    for i in range(400):
        g.file(U, f"work/Vorlagen/Vorlage_{i:03d}.{['docx', 'xlsx', 'pdf', 'pptx'][i % 4]}", ts(2018, 1 + i % 12, 1, rnd))
    # memories (≈117k)
    for y in range(2005, 2025):
        for e in rnd.sample(EVENTS, 15):
            base = f"memories/{y}/{e}"
            for i in range(rnd.randint(150, 560)):
                ext = "mp4" if rnd.random() < 0.04 else "jpg"
                src = ["Kamera", "Handy", "Handy/Bearbeitet", "Von Freunden"][i % 4]
                g.file(U, f"{base}/{src}/{e.split()[0]}_{i + 1:04d}.{ext}", ts(y, rnd.randint(1, 12), 10, rnd))
    # device-backups (≈48k)
    for dev, year in (("Laptop alt", 2015), ("Telefon 2017", 2017), ("Telefon 2020", 2020), ("Tablet", 2019)):
        base = f"device-backups/{dev}"
        for d in range(rnd.randint(60, 140)):
            for i in range(rnd.randint(40, 160)):
                g.file(U, f"{base}/Ordner {d:03d}/Teil {i % 6}/datei_{i:04d}.{['db', 'plist', 'jpg', 'txt', 'log'][i % 5]}", ts(year, 1 + i % 12, 1, rnd))
    for i in range(60):
        g.file(U, f"documents/Steuern/{2010 + i // 6}/Beleg_{i:03d}.pdf", ts(2010 + i // 6, 4, 1, rnd))
    for n in ("Ubuntu-22.04.iso", "Windows11.iso", "Treiber-Paket.exe", "Setup-Tool.msi"):
        g.file(U, f"downloads/{n}", ts(2022, 2, 2, rnd))
    g.empty_dir(U, "downloads/tmp", ts(2023, 1, 1))
    # Fotos (≈60k)
    for y in range(2005, 2027):
        photo_year(g, F, "photos", y, months=range(1, 13 if y < 2026 else 12), per_month=(100, 340), sys_chance=0.3)
    # nur NAS (nie iCloud): private/ und originals/ in der Foto-Wurzel
    for i in range(24):
        g.file(F, f"private/Dokumente/Scan_{i + 1:02d}.jpg", ts(2023, 1 + i % 12, 3, rnd))
    for i in range(40):
        g.file(F, f"originals/2019/IMG_{i + 1:04d}.HEIC", ts(2019, 1 + i % 12, 9, rnd))


def main() -> None:
    ap = argparse.ArgumentParser(description="Synthetischen Tidy-Index erzeugen (keine echten Daten).")
    ap.add_argument("out_dir", help="Zielverzeichnis")
    ap.add_argument("--only", choices=["mschuett", "mberger"], help="nur eine Sammlung")
    args = ap.parse_args()
    os.makedirs(args.out_dir, exist_ok=True)
    roots = lambda u: [  # noqa: E731
        {"id": "users", "label": "Dateien", "path": f"/srv/users/{u}"},
        {"id": "photos", "label": "Fotos & Videos", "path": f"/srv/photos/{u}"},
    ]
    no_prev = (
        "secrets/",
        "device-backups/",
        "work/stein-aber-fein/shipping/",
        "work/stein-aber-fein/invoices/",
        "work/stein-aber-fein/orders/",
        "people/",
        "documents/health/",
        "documents/finance/bank-statements/",
    )
    clip_data = make_clips()
    if args.only in (None, "mschuett"):
        Gen("mschuett", 1, "all", no_prev, clip_data, max_clips=60).write(args.out_dir, roots("mschuett"), mschuett_body)
    if args.only in (None, "mberger"):
        # Foto-Wurzel nach „iCloud ⊆ NAS“: hoch = Privat (nur NAS), iCloud-Status aus dem Abgleich
        proots = [dict(r, up="private") if r["id"] == "photos" else r for r in roots("mberger")]
        Gen("mberger", 2, "sample", ("secrets/", "device-backups/"), clip_data, max_clips=40, icloud_rate=0.92, geo=True).write(
            args.out_dir, proots, mberger_body, {"icloudAsOf": "2026-11-26"})


if __name__ == "__main__":
    main()
