"""mzMLファイルからMRMの波形を読む（Python標準機能とNumPyだけを使用）"""
import base64, zlib
import xml.etree.ElementTree as ET
import numpy as np

TIME, INTENSITY = "MS:1000595", "MS:1000515"
F64, F32, ZLIB = "MS:1000523", "MS:1000521", "MS:1000574"
NUMPRESS = {"MS:1002312", "MS:1002313", "MS:1002314", "MS:1002746", "MS:1002747", "MS:1002748"}
TARGET_MZ = ("MS:1000827", "MS:1000744", "MS:1000040")


def _tag(e):
    return e.tag.rsplit("}", 1)[-1]


def _terms(e, groups):
    """要素の中の cvParam を {番号: (値, 単位)} で返す"""
    out = {}
    for x in e.iter():
        if _tag(x) == "cvParam":
            out[x.get("accession")] = (x.get("value"), x.get("unitAccession"))
        elif _tag(x) == "referenceableParamGroupRef":
            out.update(groups.get(x.get("ref"), {}))
    return out


def _mz(chrom, name, groups):
    for x in chrom.iter():
        if _tag(x) == name:
            terms = _terms(x, groups)
            for key in TARGET_MZ:
                if key in terms:
                    return float(terms[key][0])
    return None


def read_mrm(path):
    """1つずつ (Q1, Q3, 時間[分], 強度) を返す。読み終えた部分はメモリから捨てる"""
    with open(path, "rb") as f:
        yield from _read(f)


def _read(f):
    groups, stack = {}, []
    for event, e in ET.iterparse(f, events=("start", "end")):
        if event == "start":
            stack.append(e)
            continue
        stack.pop()
        name = _tag(e)
        if name == "referenceableParamGroup":
            groups[e.get("id")] = _terms(e, {})
        elif name == "spectrum":
            stack[-1].clear()
        elif name == "chromatogram":
            q1, q3 = _mz(e, "precursor", groups), _mz(e, "product", groups)
            if q1 is not None and q3 is not None:
                t = y = None
                for b in (x for x in e.iter() if _tag(x) == "binaryDataArray"):
                    terms = _terms(b, groups)
                    if NUMPRESS & terms.keys():
                        raise ValueError("numpress圧縮のmzMLには未対応です。zlib圧縮で変換し直してください")
                    text = next((x.text for x in b if _tag(x) == "binary"), "") or ""
                    data = base64.b64decode(text)
                    if ZLIB in terms:
                        data = zlib.decompress(data) if data else b""
                    if TIME in terms:
                        t = np.frombuffer(data, "<f4" if F32 in terms else "<f8").astype(float)
                        if terms[TIME][1] == "UO:0000010":
                            t = t / 60  # 秒を分に直す
                    elif INTENSITY in terms:
                        y = np.frombuffer(data, "<f4" if F32 in terms else "<f8").astype(float)
                if t is not None and y is not None and len(t) == len(y) and len(t):
                    yield q1, q3, t, y
            stack[-1].clear()
