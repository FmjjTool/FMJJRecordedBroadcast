"""Qt-free local-version views through the shared bounded read service.

The schema-2 envelopes keep the legacy-unbound storage status explicit. This
adapter never opens an archive, aggregates a full document or binds an account.
"""

from toolbox.tcdoc import version_service


def overview(doc_key: str, *, offset: int = 0, limit: int = 200,
             expected_index: str = "") -> dict:
    return version_service.read_local_index(doc_key, offset=offset, limit=limit,
                                            expected_index=expected_index)


def open_version(doc_key: str, version_id: str, *, expected_stamp: str = "") -> dict:
    return version_service.read_local_version(doc_key, version_id,
                                              expected_stamp=expected_stamp)


def table_page(doc_key: str, version_id: str, tab_id: str, page: int = 1,
               sort_column: str = "", descending: bool = False, *,
               expected_stamp: str, page_size: int = 200) -> dict:
    return version_service.read_local_table_page(doc_key, version_id, tab_id,
        expected_stamp=expected_stamp, page=page, page_size=page_size,
        sort_column=sort_column, descending=descending)


def body_chunk(doc_key: str, version_id: str, page_id: str, *,
               expected_stamp: str, offset: int = 0, limit: int = 65536) -> dict:
    return version_service.read_local_body_chunk(doc_key, version_id, page_id,
        expected_stamp=expected_stamp, offset=offset, limit=limit)


def image(doc_key: str, version_id: str, asset_id: str, *,
          expected_stamp: str) -> tuple[bytes, str]:
    if (type(expected_stamp) is not str or len(expected_stamp) != 64
            or any(char not in "0123456789abcdef" for char in expected_stamp)):
        raise ValueError("采集版本标识无效，请重新打开版本")
    from toolbox.tcdoc.image_delivery import DeliveryBatch, safe_png

    batch = DeliveryBatch()
    pixels = version_service.preview_asset(doc_key, version_id, asset_id, batch,
                                            expected_stamp=expected_stamp)
    data = safe_png(pixels, check=batch.check)
    batch.check()
    return data, "image/png"
