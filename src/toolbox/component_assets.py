"""Reviewed publisher integrity pins for optional components (2026-11-30).

Only the fixed publisher revision metadata / independent checksum sidecar is
the trust source. Local receipts and cache hashes never establish trust.
This module performs no downloads or application configuration access.
"""
from __future__ import annotations

from types import MappingProxyType

from .component_trust import AssetSpec, ComponentTrustError

# Official ip7z/7zip release 26.06, asset 720544336: API digest and size
# authenticated the whole MSI before read-only MSI/CAB decoding (2026-12-02).
# These two hashes come from that authenticated package, never a local receipt
# or the candidate application directory. This does not verify a DLL closure.
# MSI File IDs _7z.exe / _7z.dll, sequences 6 / 5 in embedded product.cab.
SEVENZIP_MEMBERS = MappingProxyType({
    '7z.exe': (574464, 'dc0493429fe28136fcb177a0e77c9875cbb3b0bff5f2f8eeba4df302e98cef76'),
    '7z.dll': (1897984, '500db9eb17f3c21b729ba41dd02ecfe1823da05028c7e4ba129084cc74cc364e'),
})

# Gyan fixed release sidecar: packages/ffmpeg-9.1-essentials_build.zip.sha256
FFMPEG_ARCHIVE = AssetSpec(
    "ffmpeg-essentials-win64", "9.1",
    "https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.zip",
    119467219, "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd",
)

# Original publisher ModelScope repo/files API, queried at this exact revision.
ASR_PROGRAM = AssetSpec(
    "whisper-faster-win64", "63e8a9c94e116efafb015d4780a6bf711c9c326d",
    "https://www.modelscope.cn/models/bkfengg/whisper-cpp/resolve/"
    "63e8a9c94e116efafb015d4780a6bf711c9c326d/whisper-faster.exe",
    88436526, "ebad2b0ac81676ad86027ccf2e2c4ad5ec1349a296c1872e7c73f45674003209",
)

# Per-file allowlists; never consume remote file paths or a moving master branch.
ASR_MODEL_FILES = {
    'tiny': {
        'config.json': AssetSpec(
            'asr-tiny-config.json', '79540643d58f7d5827d78d8fd34197d978841a7a',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-tiny/resolve/"
            '79540643d58f7d5827d78d8fd34197d978841a7a/config.json',
            2249, 'a73a28cdfe1c43ccc7202fa333d1f89c202477271407ae9a7f19afa52039cac8',
        ),
        'model.bin': AssetSpec(
            'asr-tiny-model.bin', '79540643d58f7d5827d78d8fd34197d978841a7a',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-tiny/resolve/"
            '79540643d58f7d5827d78d8fd34197d978841a7a/model.bin',
            75538270, 'dcb76c6586fc06cbdac6dd21f14cfd129cc4cdd9dce19bf4ffa62e59cbe6e6d1',
        ),
        'tokenizer.json': AssetSpec(
            'asr-tiny-tokenizer.json', '79540643d58f7d5827d78d8fd34197d978841a7a',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-tiny/resolve/"
            '79540643d58f7d5827d78d8fd34197d978841a7a/tokenizer.json',
            2203239, 'fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab',
        ),
        'vocabulary.txt': AssetSpec(
            'asr-tiny-vocabulary.txt', '79540643d58f7d5827d78d8fd34197d978841a7a',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-tiny/resolve/"
            '79540643d58f7d5827d78d8fd34197d978841a7a/vocabulary.txt',
            459861, '34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913',
        ),
    },
    'base': {
        'config.json': AssetSpec(
            'asr-base-config.json', 'aec8175d5cd725055269134887b55f8c162b02de',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-base/resolve/"
            'aec8175d5cd725055269134887b55f8c162b02de/config.json',
            2309, '56a6d8110d311f19c8f0471e562832c7527f146b567275bfca59fcf7c184da9a',
        ),
        'model.bin': AssetSpec(
            'asr-base-model.bin', 'aec8175d5cd725055269134887b55f8c162b02de',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-base/resolve/"
            'aec8175d5cd725055269134887b55f8c162b02de/model.bin',
            145217532, 'd01c3014881c9c6f3133c182f3d2887eb6ca1c789a7538c5c007196857a0a6a9',
        ),
        'tokenizer.json': AssetSpec(
            'asr-base-tokenizer.json', 'aec8175d5cd725055269134887b55f8c162b02de',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-base/resolve/"
            'aec8175d5cd725055269134887b55f8c162b02de/tokenizer.json',
            2203239, 'fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab',
        ),
        'vocabulary.txt': AssetSpec(
            'asr-base-vocabulary.txt', 'aec8175d5cd725055269134887b55f8c162b02de',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-base/resolve/"
            'aec8175d5cd725055269134887b55f8c162b02de/vocabulary.txt',
            459861, '34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913',
        ),
    },
    'small': {
        'config.json': AssetSpec(
            'asr-small-config.json', '64d190b68b8763d051c645fb876ee6d41e73637b',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-small/resolve/"
            '64d190b68b8763d051c645fb876ee6d41e73637b/config.json',
            2370, 'b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828',
        ),
        'model.bin': AssetSpec(
            'asr-small-model.bin', '64d190b68b8763d051c645fb876ee6d41e73637b',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-small/resolve/"
            '64d190b68b8763d051c645fb876ee6d41e73637b/model.bin',
            483546902, '3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671',
        ),
        'tokenizer.json': AssetSpec(
            'asr-small-tokenizer.json', '64d190b68b8763d051c645fb876ee6d41e73637b',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-small/resolve/"
            '64d190b68b8763d051c645fb876ee6d41e73637b/tokenizer.json',
            2203239, 'fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab',
        ),
        'vocabulary.txt': AssetSpec(
            'asr-small-vocabulary.txt', '64d190b68b8763d051c645fb876ee6d41e73637b',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-small/resolve/"
            '64d190b68b8763d051c645fb876ee6d41e73637b/vocabulary.txt',
            459861, '34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913',
        ),
    },
    'medium': {
        'config.json': AssetSpec(
            'asr-medium-config.json', 'e6d4b48da83aaff0dd0d9dc49d2ebd965a012b1a',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-medium/resolve/"
            'e6d4b48da83aaff0dd0d9dc49d2ebd965a012b1a/config.json',
            2257, '3622a2ddc41ec0e0fd4e68c13c6830f03b90c38d89aaad184de02c8c642cf807',
        ),
        'model.bin': AssetSpec(
            'asr-medium-model.bin', 'e6d4b48da83aaff0dd0d9dc49d2ebd965a012b1a',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-medium/resolve/"
            'e6d4b48da83aaff0dd0d9dc49d2ebd965a012b1a/model.bin',
            1527906378, '9b45e1009dcc4ab601eff815b61d80e60ce3fd8c74c1a14f4a282258286b51ae',
        ),
        'tokenizer.json': AssetSpec(
            'asr-medium-tokenizer.json', 'e6d4b48da83aaff0dd0d9dc49d2ebd965a012b1a',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-medium/resolve/"
            'e6d4b48da83aaff0dd0d9dc49d2ebd965a012b1a/tokenizer.json',
            2203239, 'fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab',
        ),
        'vocabulary.txt': AssetSpec(
            'asr-medium-vocabulary.txt', 'e6d4b48da83aaff0dd0d9dc49d2ebd965a012b1a',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-medium/resolve/"
            'e6d4b48da83aaff0dd0d9dc49d2ebd965a012b1a/vocabulary.txt',
            459861, '34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913',
        ),
    },
    'large-v3': {
        'config.json': AssetSpec(
            'asr-large-v3-config.json', '792d4a7900e25db2618b6f0655fad2ec9b41df7c',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-large-v3/resolve/"
            '792d4a7900e25db2618b6f0655fad2ec9b41df7c/config.json',
            2394, 'a9306624f5ec14270a014b647e5c316b6e03a662c369758d1b90697a7b0655b9',
        ),
        'model.bin': AssetSpec(
            'asr-large-v3-model.bin', '792d4a7900e25db2618b6f0655fad2ec9b41df7c',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-large-v3/resolve/"
            '792d4a7900e25db2618b6f0655fad2ec9b41df7c/model.bin',
            3087284237, '69f74147e3334731bc3a76048724833325d2ec74642fb52620eda87352e3d4f1',
        ),
        'preprocessor_config.json': AssetSpec(
            'asr-large-v3-preprocessor_config.json', '792d4a7900e25db2618b6f0655fad2ec9b41df7c',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-large-v3/resolve/"
            '792d4a7900e25db2618b6f0655fad2ec9b41df7c/preprocessor_config.json',
            340, '7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711',
        ),
        'tokenizer.json': AssetSpec(
            'asr-large-v3-tokenizer.json', '792d4a7900e25db2618b6f0655fad2ec9b41df7c',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-large-v3/resolve/"
            '792d4a7900e25db2618b6f0655fad2ec9b41df7c/tokenizer.json',
            2480617, '6d8cbd7cd0d8d5815e478dac67b85a26bbe77c1f5e0c6d76d1ce2abc0e5f21ca',
        ),
        'vocabulary.json': AssetSpec(
            'asr-large-v3-vocabulary.json', '792d4a7900e25db2618b6f0655fad2ec9b41df7c',
            "https://www.modelscope.cn/models/pengzhendong/faster-whisper-large-v3/resolve/"
            '792d4a7900e25db2618b6f0655fad2ec9b41df7c/vocabulary.json',
            1068114, 'c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1',
        ),
    },
}


# 周边扫描件精裁模型（可选，存放于统一模型目录 models/scan_crop/）。
# BiRefNet 官方 GitHub Release v1 固定资产，大小与 SHA-256 由隔离评测下载后实测。
SCAN_BIREFNET_HR = AssetSpec(
    "scan-birefnet-hr-general", "birefnet-hr-general-epoch-130",
    "https://github.com/ZhengPeng7/BiRefNet/releases/download/v1/"
    "BiRefNet_HR-general-epoch_130.onnx",
    1098928953,
    "db0217e99b25e0c4f6f4dca2892ff1f7ea7aba38fb6ad84f93122a4024be536a",
    ("release-assets.githubusercontent.com", "objects.githubusercontent.com"),
)
# 官方 GitHub 不可达时的备用传输；仍按官方发布资产长度与 SHA-256 逐字节校验。
SCAN_BIREFNET_HR_MIRROR = AssetSpec(
    "scan-birefnet-hr-general-mirror", "birefnet-hr-general-epoch-130",
    "https://gh-proxy.com/https://github.com/ZhengPeng7/BiRefNet/releases/download/"
    "v1/BiRefNet_HR-general-epoch_130.onnx",
    1098928953,
    "db0217e99b25e0c4f6f4dca2892ff1f7ea7aba38fb6ad84f93122a4024be536a",
    (),
)

# HuggingFace 社区 ONNX 仓库固定提交 d5b7de42af8e81934c516f391925cc7aad95f507；
# 文件名、长度和 SHA-256 均取自官方 HF API 在该提交下的 LFS 元数据。
_SAM_COMMIT = "d5b7de42af8e81934c516f391925cc7aad95f507"
_SAM_SPECS_RAW = {
    "vision_encoder.onnx": (
        702836, "6fd992cf796e6ad5a29f3b92a127f2ce33f7f320d63c8b3f02bf3775f5f692f4"),
    "vision_encoder.onnx_data": (
        305746496, "f8a5f1b14d02eb7ed3b3576ad6774b8ebcfef6cc20674d5f316d6144c60a08a5"),
    "prompt_encoder_mask_decoder.onnx": (
        213114, "f39eeec20243ed1c8f2cd013812e77813d937ddbc800fa4bc703761adc7e63cd"),
    "prompt_encoder_mask_decoder.onnx_data": (
        20958208, "445cd3f72a218815db10e336f4f1c46a6eb2713a0160a85af5365134607f32a7"),
}


def _sam_specs(host):
    return MappingProxyType({
        name: AssetSpec(
            "scan-sam21-" + name.replace("_", "-").replace(".", "-"),
            "sam2.1-base-plus-" + _SAM_COMMIT[:12],
            f"https://{host}/onnx-community/sam2.1-hiera-base-plus-ONNX/resolve/"
            f"{_SAM_COMMIT}/onnx/{name}",
            size, digest,
            ("cas-bridge.xethub.hf.co", "cdn-lfs.huggingface.co",
             "cdn-lfs-us-1.hf.co", "cdn-lfs-eu-1.hf.co"),
        )
        for name, (size, digest) in _SAM_SPECS_RAW.items()
    })


SCAN_SAM21_FILES = _sam_specs("huggingface.co")
# 官方主机不可达时的备用传输；内容仍须逐文件匹配官方提交的 LFS 长度与 SHA-256。
SCAN_SAM21_MIRROR_FILES = _sam_specs("hf-mirror.com")


def model_specs(key):
    if not isinstance(key, str) or key not in ASR_MODEL_FILES:
        raise ComponentTrustError("转写模型不在固定可信清单中，已停止操作")
    return dict(ASR_MODEL_FILES[key])


def require_clip_asset():
    # Publisher HF metadata was not reachable; a mirror is not a trust source.
    raise ComponentTrustError("图识别推荐下载缺少发布者固定完整性清单，已停止；可选择自行持有的本地模型")


def require_browser_assets():
    # A verified Playwright wheel alone does not authenticate its browser ZIP.
    raise ComponentTrustError("采集内核缺少独立完整性清单，已停止下载；可使用系统 Edge 或 Chrome")
