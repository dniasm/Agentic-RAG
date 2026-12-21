"""Checks on an uploaded file's bytes before it is stored (library.add_file).

    normalize_text(data)  -> UTF-8 bytes for a .txt/.md saved as UTF-16 ("Unicode" in Notepad), with or without a
                             BOM: the indexer and the editor read UTF-8, so it was indexed as "T h e  p u m p" and could
                             not be found. Anything else is kept byte for byte (the editor keeps a UTF-8 BOM and refuses
                             to open other encodings rather than rewrite them; ingestion reads those as cp1252).
    check_docx(data)      -> raises UnsafeFile for a .docx (a zip) that is not a zip, or whose parts would unpack to
                             more than MAX_DOCX_UNPACKED bytes, at a ratio over MAX_RATIO, or into MAX_ENTRIES parts:
                             python-docx reads each part whole into memory, so one zip bomb could take the server down.
                             Python's zipfile never returns more than a part's declared size, so the declared sizes
                             are the bound.
"""
import io
import zipfile

MAX_DOCX_UNPACKED = 200 * 1024 * 1024
MAX_RATIO = 200
MAX_ENTRIES = 5000


class UnsafeFile(ValueError):
    pass


def normalize_text(data: bytes) -> bytes:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16").encode("utf-8")
    try:
        data.decode("utf-8")
        return data
    except UnicodeDecodeError:
        pass
    sample = data[:4000]
    if len(sample) >= 4 and sample.count(0) > len(sample) // 4:   # UTF-16 without a BOM: every other byte is 0
        even_zeros = sample[0::2].count(0)
        try:
            return data.decode("utf-16-be" if even_zeros > sample[1::2].count(0) else "utf-16-le").encode("utf-8")
        except UnicodeDecodeError:
            pass
    return data


def check_docx(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = z.infolist()
    except (zipfile.BadZipFile, ValueError, OSError):
        raise UnsafeFile("This .docx file is damaged or isn't a Word document.") from None
    if len(infos) > MAX_ENTRIES:
        raise UnsafeFile("This .docx file has too many parts to open safely.")
    unpacked = sum(i.file_size for i in infos)
    packed = sum(i.compress_size for i in infos) or 1
    if unpacked > MAX_DOCX_UNPACKED or unpacked / packed > MAX_RATIO:
        raise UnsafeFile("This .docx file unpacks to far more data than its size; it can't be opened safely.")
