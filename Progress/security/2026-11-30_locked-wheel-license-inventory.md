# 固定生产 wheel 的许可证据清单

> 本文件是三项依赖更新前的历史清单；当前 certifi 2026.11.20、soupsieve 4.1.3、urllib3 2.8.0 的许可原文摘要、完整 57 包现行版本及六组未决项进展见 [SEC-14 复查](2026-11-30_sec14-review.md)。三份替换许可文件内容摘要与旧版相同，版本目录不同；Qt/flatbuffers 取得上游全文不等于实际分发义务已完成，pillow-heif 的随包声明与实测二进制版本不一致仍阻塞。

日期：2026-11-30（北京时间）。范围：现有 CPython 3.12 / Windows AMD64 生产锁的 57 个固定 wheel。本批只静态读取已验证缓存；未联网取许可、未执行 wheel 代码、未安装依赖、未构建或发布，未接入真实配置、凭据或运行实例。

## 结论与证据口径

57/57 个 wheel 再次通过固定长度与 SHA-256 核对，共 417729087 字节；每包唯一 METADATA 的名称及版本与生产锁一致。54 个 wheel 内发现共 114 个许可/NOTICE/版权及声明关联文件候选，其中 53 个在 .dist-info 内有候选。88 条 License-File 声明均能映射到 wheel 内实际文件。21 个 wheel 含合计 632 个按 .exe/.dll/.pyd/.so/.dylib 后缀识别的文件，不含静态链接组件及其它扩展名。

114 是文件候选数量，不是 114 种许可证，也不表示所有第三方权利声明已发现或审阅。按文件名、licenses 路径和 License-File 声明定位；不把 packaging/licenses 中的 Python 实现当许可原文，不通过导入包来取得元数据。未穷举源码头、二进制资源、嵌套归档或每个项目引用的外部原文。

下表 E 为 METADATA 的 License-Expression 原值，L 为传统 License 原值，C 为仅有 License classifier 的原值；均为发行者随该 wheel 携带的声明，不统一改写为推定 SPDX 结论。空值不推断为无许可或公有领域。文件路径、长度与摘要见后表；原文与完整 ZIP 条目清单保存在本批 _smoking/security5_20261130_licenses/wheel_license_inventory.json，未提交原文副本。

本批完成了固定 wheel 的许可证据盘点和已证明的声明纠偏，**没有完成许可兼容性、分发义务落实或可发布审查**。现有项目 GPL-3.0 声明、pip 安装成功和摘要一致均不替代这些结论。

## 明确未解决的分发审查项

| 编号 | 固定产物内实际证据 | 剩余核对与当前结论 |
| --- | --- | --- |
| L-01 | pillow-heif 1.7.0 的 METADATA 为 BSD-3-Clause；LICENSES_bundled.txt 将 binary wheels 列为 GPLv2，并列 libheif/libde265 的 LGPLv3、x265 的 GPLv2 和 MinGW 运行库条款。 | 不能再把源码 BSD 声明作为该 wheel 全部二进制许可；须核对 GPL 版本/例外、对应源码和组合分发条件，未判定兼容或不兼容，未放行此产物分发。 |
| L-02 | PyMuPDF 2.0 的 License 和 64 字节 COPYING 均为 AGPL 3.0 / Artifex Commercial 双许可短声明。 | 本批未找到单独许可全文候选；须确定授权选项、对应源码及分发/网络使用条件，不能把短声明当作全文或推断已有商业授权。 |
| L-03 | PySide6、Essentials、Addons、shiboken6 6.11.2 的 E 为 LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only；各 wheel 只找到一份 LicenseRef-Qt-Commercial.txt 候选；该文件是商业许可说明。 | 元数据开源表达式与商业说明分别保留；须核对实际 Qt 模块及所有内嵌第三方声明、许可全文、源码与可替换性，不能由项目 GPL 名称或文件存在推导义务已全部履行。 |
| L-04 | flatbuffers 25.12.19 的 L 为 Apache 2.0，但整个 wheel 未发现匹配规则的单独许可/NOTICE 文件，也没有 License-File 声明。 | 尚须从对应版本可信上游核对并补充所需原文和 NOTICE；不把候选为零等同无授权。 |
| L-05 | pymupdf-layout 2.0 与 pymupdf4llm 2.0 均仅含 WHEEL、METADATA、RECORD；元数据自述是升级兼容用 empty package，无许可字段、classifier 或单独许可文件。 | 确认这两个特定 wheel 没有代码文件；不将旧 1.x 的库/许可推套到 2.0 占位包，元数据分发依据仍待上游核对。 |
| L-06 | NumPy 的 E 为 BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0；Pillow、lxml、onnxruntime、Playwright/Node、pywin32 等还携带汇总/独立第三方声明。 | 已定位并哈希文件，未逐项映射所有原生库、例外、源码与实际打包保留结果；包级 MIT/BSD 不作为内嵌全部组件的统一结论。 |

FFmpeg、ASR 程序/模型、代理内核、CLIP、浏览器独立下载、7-Zip、Python 解释器和 PyInstaller 等未纳入这 57 个 wheel 的许可验收；不能用本清单替代工具链和 FULL 的独立发布门禁。漏洞库刷新、Pillow 实际可达性、应用/平台兼容和冷缓存时限亦不在本批验证内。

## 57 包逐项声明

| 固定包 | 版本 | 声明来源与原值 | 候选文件 | 原生后缀文件 |
| --- | --- | --- | ---: | ---: |
| annotated-types | 0.8.0 | E: MIT | 1 | 0 |
| anyio | 4.15.1 | E: MIT | 1 | 0 |
| beautifulsoup4 | 4.15.0 | L: MIT License | 2 | 0 |
| certifi | 2026.7.22 | L: MPL-2.0 | 1 | 0 |
| cffi | 2.1.1 | E: MIT-0 | 1 | 1 |
| charset-normalizer | 3.5.1 | L: MIT | 1 | 2 |
| colorama | 0.4.6 | C: License :: OSI Approved :: BSD License | 1 | 0 |
| cryptography | 50.0.1 | E: Apache-2.0 OR BSD-3-Clause | 3 | 1 |
| et-xmlfile | 2.0.0 | L: MIT | 3 | 0 |
| flatbuffers | 25.12.19 | L: Apache 2.0 | 0 | 0 |
| greenlet | 3.5.6 | E: MIT AND PSF-2.0 | 2 | 3 |
| h11 | 0.16.0 | L: MIT | 1 | 0 |
| httpcore | 1.0.9 | E: BSD-3-Clause | 1 | 0 |
| httpx | 0.28.1 | L: BSD-3-Clause | 1 | 0 |
| idna | 3.19 | E: BSD-3-Clause | 1 | 0 |
| lxml | 6.1.3 | L: BSD-3-Clause | 2 | 7 |
| markdown-it-py | 4.2.0 | C: License :: OSI Approved :: MIT License | 2 | 0 |
| mdurl | 0.1.2 | C: License :: OSI Approved :: MIT License | 1 | 0 |
| mutagen | 1.48.1 | E: GPL-2.0-or-later | 1 | 0 |
| networkx | 3.7 | E: BSD-3-Clause | 1 | 0 |
| numpy | 2.5.4 | E: BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | 20 | 21 |
| onnxruntime | 1.31.1 | L: MIT License | 2 | 3 |
| openpyxl | 3.1.5 | L: MIT | 1 | 0 |
| packaging | 26.3 | E: Apache-2.0 OR BSD-2-Clause | 3 | 0 |
| pillow | 13.0.0 | E: MIT-CMU | 1 | 8 |
| pillow-heif | 1.7.0 | L: BSD-3-Clause | 2 | 7 |
| playwright | 1.62.0 | E: Apache-2.0 | 8 | 1 |
| protobuf | 7.36.2 | L: 3-Clause BSD License | 1 | 1 |
| psutil | 7.2.2 | L: BSD-3-Clause | 1 | 1 |
| pycparser | 3.0 | E: BSD-3-Clause | 1 | 0 |
| pycryptodome | 3.23.0 | L: BSD, Public Domain | 2 | 42 |
| pycryptodomex | 3.24.2 | L: BSD, Public Domain | 2 | 42 |
| pydantic | 2.13.5 | E: MIT | 1 | 0 |
| pydantic-core | 2.46.5 | E: MIT | 1 | 1 |
| pyee | 13.0.1 | L: MIT | 1 | 0 |
| pygments | 2.21.0 | E: BSD-2-Clause | 2 | 0 |
| pymupdf | 2.0 | L: Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial License | 1 | 5 |
| pymupdf-layout | 2.0 | 未声明（见 L-05） | 0 | 0 |
| pymupdf4llm | 2.0 | 未声明（见 L-05） | 0 | 0 |
| pyside6 | 6.11.2 | L: LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | 1 | 0 |
| pyside6-addons | 6.11.2 | L: LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | 1 | 181 |
| pyside6-essentials | 6.11.2 | L: LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | 1 | 235 |
| python-docx | 1.2.0 | L: MIT | 1 | 0 |
| pywin32 | 312 | L: PSF | 17 | 57 |
| pyyaml | 6.0.3 | L: MIT | 1 | 1 |
| pyzipper | 0.4.0 | E: MIT | 3 | 0 |
| qrcode | 8.2 | L: BSD | 1 | 0 |
| requests | 2.34.2 | L: Apache-2.0 | 2 | 0 |
| rich | 15.0.0 | L: MIT | 1 | 0 |
| send2trash | 2.2.0 | E: BSD-3-Clause | 1 | 0 |
| shiboken6 | 6.11.2 | L: LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | 1 | 12 |
| soupsieve | 2.9.2 | E: MIT | 1 | 0 |
| tabulate | 0.10.0 | E: MIT | 1 | 0 |
| typing-extensions | 4.16.0 | E: PSF-2.0 | 1 | 0 |
| typing-inspection | 0.4.4 | E: MIT | 1 | 0 |
| urllib3 | 2.7.0 | E: MIT | 1 | 0 |
| websocket-client | 1.9.2 | L: Apache-2.0 | 1 | 0 |

## 逐包证据路径与 SHA-256

wheel 完整来源 URL、长度和摘要以 src/toolbox/dependency_lock.py 为权威；下列摘要从本批缓存重新计算后与其核对。路径均为 wheel 内路径，SHA-256 对应原始字节，不经过文本换行转换。

### annotated-types 0.8.0

- wheel：`annotated_types-0.8.0-py3-none-any.whl`；13427 字节；SHA-256：`f072f4d804ea359e4eaf198b1af7a8b0943881a87f31bb764f8bf219bb9419e0`。
- METADATA：`annotated_types-0.8.0.dist-info/METADATA`；SHA-256：`614985b278f601b8ef863f82783b991cc3ada4b89f592eb71c7c48c5f2ef2298`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `annotated_types-0.8.0.dist-info/licenses/LICENSE` | 1083 | `fe1049884b1a0d9342901e88e07f32925d24b3121d9972b6a6805fb9824b095d` |

### anyio 4.15.1

- wheel：`anyio-4.15.1-py3-none-any.whl`；132079 字节；SHA-256：`6152fdbbf9a77fdec97731721bebf7c4c44f7c29b424b0065826173efc7ed101`。
- METADATA：`anyio-4.15.1.dist-info/METADATA`；SHA-256：`043aecb571af7189e8a6c528f5d8e32545f1b2cdfaaf761d51e6d5b67ea3ca81`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `anyio-4.15.1.dist-info/licenses/LICENSE` | 1081 | `5361ac9dc58f2ef5fd2e9b09c68297c17f04950909bbc8023bdb82eacf22c2b0` |

### beautifulsoup4 4.15.0

- wheel：`beautifulsoup4-4.15.0-py3-none-any.whl`；109924 字节；SHA-256：`d6f88de62e1d4e38ecb1077eb9724cd0eff29d2a08ca16a401e9b9e93f117cf9`。
- METADATA：`beautifulsoup4-4.15.0.dist-info/METADATA`；SHA-256：`b2f888103259f1607c85f3b1163be1bc49fc9941a3243c3b89a21075bfc6d4fb`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `beautifulsoup4-4.15.0.dist-info/licenses/AUTHORS` | 2201 | `b989238918e1fdac1e46717cb405b63e92497a272413af0d989c1df6c8abcb6f` |
| `beautifulsoup4-4.15.0.dist-info/licenses/LICENSE` | 1441 | `55b4d8d4b1e5bc86d10efac91b74c87bcb77526b0f5b9edaf8b9cd2adc7397b2` |

### certifi 2026.7.22

- wheel：`certifi-2026.7.22-py3-none-any.whl`；136983 字节；SHA-256：`62f22742b58a1a33014a2b6b706588a8d7e2a88ae7bd1a6ebe8c992928483775`。
- METADATA：`certifi-2026.7.22.dist-info/METADATA`；SHA-256：`ef5af1638fbb23676ac3c5777dfcfc2cd9c348fe4172ed5ba3d277655b248090`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `certifi-2026.7.22.dist-info/licenses/LICENSE` | 989 | `e93716da6b9c0d5a4a1df60fe695b370f0695603d21f6f83f053e42cfc10caf7` |

### cffi 2.1.1

- wheel：`cffi-2.1.1-cp312-cp312-win_amd64.whl`；185919 字节；SHA-256：`f53e442b08449d42821fa4a4fba000095af9f62742a500f978a9f557ec44339a`。
- METADATA：`cffi-2.1.1.dist-info/METADATA`；SHA-256：`67b6a7595df7ede2195016a05d285faa7d362a8f57c238984edb8bb674b5770d`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `cffi-2.1.1.dist-info/licenses/LICENSE` | 1123 | `5ba24ddc57067f9249add644c3afc41a5d6dc37e23433ef759d95df370b0af63` |

### charset-normalizer 3.5.1

- wheel：`charset_normalizer-3.5.1-cp312-cp312-win_amd64.whl`；200551 字节；SHA-256：`3617ac3cfd8b9888f145ad89dd6e692285834b0201c6074a5eeaad3fd4d668c2`。
- METADATA：`charset_normalizer-3.5.1.dist-info/METADATA`；SHA-256：`f00192aad9979ce50bdab2bfd471ad0705aee5a33f4bf6d27c1bd24417c873e5`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `charset_normalizer-3.5.1.dist-info/licenses/LICENSE` | 1092 | `18577485d3704f1a479ded8e573c0976cfed315fd2fd17983fa988da4c2f70d1` |

### colorama 0.4.6

- wheel：`colorama-0.4.6-py2.py3-none-any.whl`；25335 字节；SHA-256：`4f1d9991f5acc0ca119f9d443620b77f9d6b33703e51011c16baf57afb285fc6`。
- METADATA：`colorama-0.4.6.dist-info/METADATA`；SHA-256：`7baed29eb50c3b29bdb33ff84e3177bf1bc05784f7685ecdcaa4471c7dd810cc`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `colorama-0.4.6.dist-info/licenses/LICENSE.txt` | 1491 | `cac35c02686e5d04a5a7140bfb3b36e73aed496656e891102e428886d7930318` |

### cryptography 50.0.1

- wheel：`cryptography-50.0.1-cp311-abi3-win_amd64.whl`；3842826 字节；SHA-256：`aed8db4f6d71c51efb89530e12d9464e7bf2923d46c3205dc794a2a93f8c0648`。
- METADATA：`cryptography-50.0.1.dist-info/METADATA`；SHA-256：`8e9b5570da4686848ee5c6bb83fffc224bcddf9793136731dd050ce0c05fffe2`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `cryptography-50.0.1.dist-info/licenses/LICENSE` | 197 | `3e0c7c091a948b82533ba98fd7cbb40432d6f1a9acbf85f5922d2f99a93ae6bb` |
| `cryptography-50.0.1.dist-info/licenses/LICENSE.APACHE` | 11360 | `aac73b3148f6d1d7111dbca32099f68d26c644c6813ae1e4f05f6579aa2663fe` |
| `cryptography-50.0.1.dist-info/licenses/LICENSE.BSD` | 1532 | `602c4c7482de6479dd2e9793cda275e5e63d773dacd1eca689232ab7008fb4fb` |

### et-xmlfile 2.0.0

- wheel：`et_xmlfile-2.0.0-py3-none-any.whl`；18059 字节；SHA-256：`7a91720bc756843502c3b7504c77b8fe44217c85c537d85037f0f536151b2caa`。
- METADATA：`et_xmlfile-2.0.0.dist-info/METADATA`；SHA-256：`0e97d7ea909ed0fbe03d88bc8b6f58677cee1b07bd3353ce361cd2405915204e`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `et_xmlfile-2.0.0.dist-info/AUTHORS.txt` | 82 | `7f038029ea5463605dd2278d300099a381bce9e90dda83ccab2042346b6c8107` |
| `et_xmlfile-2.0.0.dist-info/LICENCE.python` | 14688 | `4ccdaaebc0f44b83720ec0399bb7ab329adce067dd62f73c5535a2dc05628ab2` |
| `et_xmlfile-2.0.0.dist-info/LICENCE.rst` | 1131 | `0c84bb42f5d367e5ebf9fc2dde35b16141df5ee0fdc189250858bc6c5560f69e` |

### flatbuffers 25.12.19

- wheel：`flatbuffers-25.12.19-py2.py3-none-any.whl`；26661 字节；SHA-256：`7634f50c427838bb021c2d66a3d1168e9d199b0607e6329399f04846d42e20b4`。
- METADATA：`flatbuffers-25.12.19.dist-info/METADATA`；SHA-256：`9f38239f96faa21522a6aadab6912e1e560708bbe9c9f696a0679c9403fa089e`。

按本批规则未发现单独声明文件候选；参见 L-04/L-05。

### greenlet 3.5.6

- wheel：`greenlet-3.5.6-cp312-cp312-win_amd64.whl`；324203 字节；SHA-256：`7ac4abb3877c43af320392c664774eef6fa2cc063c79a55fc02d844a3cbe7395`。
- METADATA：`greenlet-3.5.6.dist-info/METADATA`；SHA-256：`cf2d7aec2b6ba3bafc9c9fddbb767a18921f119e5201d1bdbe64f5a34a27dc3f`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `greenlet-3.5.6.dist-info/licenses/LICENSE` | 1464 | `ab977b654605670319509481ece49198f405a129372ac38c96f51cd96c2f452e` |
| `greenlet-3.5.6.dist-info/licenses/LICENSE.PSF` | 2471 | `69efa689cc7aec7736236d3039c1d665e4b0c734a5bfea5abf633023abb2fff4` |

### h11 0.16.0

- wheel：`h11-0.16.0-py3-none-any.whl`；37515 字节；SHA-256：`63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86`。
- METADATA：`h11-0.16.0.dist-info/METADATA`；SHA-256：`28f326098ac09fcba79b8f180f96087c841fe2456215cb7b872a9c7d5cd19d64`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `h11-0.16.0.dist-info/licenses/LICENSE.txt` | 1124 | `37db5bb85926db28a427a25867f10b1232003aea1be69ccb851138adb8e6f361` |

### httpcore 1.0.9

- wheel：`httpcore-1.0.9-py3-none-any.whl`；78784 字节；SHA-256：`2d400746a40668fc9dec9810239072b40b4484b640a8c38fd654a024c7a1bf55`。
- METADATA：`httpcore-1.0.9.dist-info/METADATA`；SHA-256：`fe2d4fda6199128978779e0cf27f3c045c531863fcdd987eacc74f3a18d41c21`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `httpcore-1.0.9.dist-info/licenses/LICENSE.md` | 1518 | `fdcb59154c74cbaba16a11242f7740bea9f23d6feb5547917d8c5f94a80392a5` |

### httpx 0.28.1

- wheel：`httpx-0.28.1-py3-none-any.whl`；73517 字节；SHA-256：`d909fcccc110f8c7faf814ca82a9a4d816bc5a6dbfea25d6591d6985b8ba59ad`。
- METADATA：`httpx-0.28.1.dist-info/METADATA`；SHA-256：`febb9b0f8f3e80d57c8199c304f35c4336e8581d1d18d7983c92766b82793b25`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `httpx-0.28.1.dist-info/licenses/LICENSE.md` | 1508 | `4ec59d544f12b5f539a3a716fd321ac58ccd8030b465221f2c880200cdf28d8d` |

### idna 3.19

- wheel：`idna-3.19-py3-none-any.whl`；68550 字节；SHA-256：`815e7be7a7806d54abb586dc943addc79e8b2ee16915059658cbeff4b1b43bf4`。
- METADATA：`idna-3.19.dist-info/METADATA`；SHA-256：`4d113161aca8582e8d28fddf3ea50f19b607209c2b3e4364379a163454680084`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `idna-3.19.dist-info/licenses/LICENSE.md` | 1541 | `1a9a4f0e3d479a27240ddd59a9137a66ab4a0f9dfdc8ca6188cc0bfd85187f04` |

### lxml 6.1.3

- wheel：`lxml-6.1.3-cp312-cp312-win_amd64.whl`；4005999 字节；SHA-256：`3e9a00d1c2c30936f7add097c41afc5da6556c580909104aafd382cac92a855c`。
- METADATA：`lxml-6.1.3.dist-info/METADATA`；SHA-256：`4038f4e4decac1c15eb5fd883abf1370f2df9b176b53bd172dd709d4542e2a48`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `lxml-6.1.3.dist-info/licenses/LICENSE.txt` | 1538 | `e7c3ce8d76331b0101cc46790ab43958ea90a364bcf962ed8763d5a818340e69` |
| `lxml-6.1.3.dist-info/licenses/LICENSES.txt` | 6348 | `df682c668de65321677b5e4861dca4128a8bad8067f230956e9da3f985b3d398` |

### markdown-it-py 4.2.0

- wheel：`markdown_it_py-4.2.0-py3-none-any.whl`；91687 字节；SHA-256：`9f7ebbcd14fe59494226453aed97c1070d83f8d24b6fc3a3bcf9a38092641c4a`。
- METADATA：`markdown_it_py-4.2.0.dist-info/METADATA`；SHA-256：`72c36ff516755443b1ecb61e17b2567a990230b49a504b0eb0c42d5f82448a9c`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `markdown_it_py-4.2.0.dist-info/licenses/LICENSE` | 1078 | `4a2260d6e2cd0f5a151a1e86dbfe7d3ed552b1e2beabf9941c1ba5c49cbce484` |
| `markdown_it_py-4.2.0.dist-info/licenses/LICENSE.markdown-it` | 1073 | `792c48c5a849a15fdf9e37e8bcf9e6d1dd13b32b46c642a748a0a46a9919d473` |

### mdurl 0.1.2

- wheel：`mdurl-0.1.2-py3-none-any.whl`；9979 字节；SHA-256：`84008a41e51615a49fc9966191ff91509e3c40b939176e643fd50a5c2196b8f8`。
- METADATA：`mdurl-0.1.2.dist-info/METADATA`；SHA-256：`b53b29d48f499367053fda3c81e7ce27d2558380ebbf83e66023b02eb7ddd25d`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `mdurl-0.1.2.dist-info/LICENSE` | 2338 | `7c605df6e28667a9603118e98274f64a49ce3eed0d26fccce9534a345e0ef955` |

### mutagen 1.48.1

- wheel：`mutagen-1.48.1-py3-none-any.whl`；195706 字节；SHA-256：`4f077fe87d3fc7fba259aa63d8c026b18382ca6a42ef37c61e16f1b1b5b82fe7`。
- METADATA：`mutagen-1.48.1.dist-info/METADATA`；SHA-256：`cd882f5f900d6d0ef2951b0c9898d14b6ab881fda89b924dbebbe12441f94118`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `mutagen-1.48.1.dist-info/licenses/COPYING` | 18092 | `8177f97513213526df2cf6184d8ff986c675afb514d4e68a404010521b880643` |

### networkx 3.7

- wheel：`networkx-3.7-py3-none-any.whl`；2142205 字节；SHA-256：`e3fd2c13a7814cee3746340d8d7f8598a67f16a58bf47fb7f8793fab6efca1b0`。
- METADATA：`networkx-3.7.dist-info/METADATA`；SHA-256：`ffcf42a343af6ffc54ff9cc4c09cf9638cd73b131370f395abd11b630186c90c`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `networkx-3.7.dist-info/licenses/LICENSE.txt` | 1763 | `6025f323ea29dc2f0ee0abd9523bf910186f55b0e148e6ebf646c55566278e2e` |

### numpy 2.5.4

- wheel：`numpy-2.5.4-cp312-cp312-win_amd64.whl`；12573091 字节；SHA-256：`a7b1b6353e36a7e50de2973a38d705c88ee93adcf120673cee7f45a4a3fa223a`。
- METADATA：`numpy-2.5.4.dist-info/METADATA`；SHA-256：`e2b909d6a37d76c2bc130f528d7fed0c517322bce16dc7846b6a6df30e200403`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `numpy/ma/LICENSE` | 1616 | `d78dbb208b80d92b4d333e41a4baae50d12444f46e53199fa7726a91de6e2da7` |
| `numpy/random/LICENSE.md` | 3582 | `b4bc2f4fa1c95778f1ed3dd8f14706bece399475b978f9f34b5d3cd72521b48a` |
| `numpy/_core/include/numpy/random/LICENSE.txt` | 1039 | `d544761558b510866c21f7e8a2d5716fca76e0b98117e3b6b86314db7244d150` |
| `numpy-2.5.4.dist-info/licenses/LICENSE.txt` | 45831 | `a804dff0ead9fadc5293456410bcbfc32bf024be9c4513459663fb7b442d2341` |
| `numpy-2.5.4.dist-info/licenses/numpy/fft/pocketfft/LICENSE.md` | 1523 | `8db000e158c162e7249787852d8c69764706502ccee725c06641b31c1e95c8af` |
| `numpy-2.5.4.dist-info/licenses/numpy/linalg/lapack_lite/LICENSE.txt` | 2314 | `19060ef465e1797d682ee0fc3081bd25ab1395e995e43d25c9d13c95d9a3cd6b` |
| `numpy-2.5.4.dist-info/licenses/numpy/ma/LICENSE` | 1616 | `d78dbb208b80d92b4d333e41a4baae50d12444f46e53199fa7726a91de6e2da7` |
| `numpy-2.5.4.dist-info/licenses/numpy/random/LICENSE.md` | 3582 | `b4bc2f4fa1c95778f1ed3dd8f14706bece399475b978f9f34b5d3cd72521b48a` |
| `numpy-2.5.4.dist-info/licenses/numpy/random/src/distributions/LICENSE.md` | 2805 | `cf5619f25b112d5ce7c896efffc8e610bcb345dfadcc19f2c1460aa48fff2c9e` |
| `numpy-2.5.4.dist-info/licenses/numpy/random/src/mt19937/LICENSE.md` | 2986 | `92c10699884321f1c2947fe2a70ab23b0fbf1507f756d89dd08f38c61fc3d4fa` |
| `numpy-2.5.4.dist-info/licenses/numpy/random/src/pcg64/LICENSE.md` | 1176 | `41190663b77bee5302386495a07b7eabfbfa571aa0ae2f11da6764162062fc4f` |
| `numpy-2.5.4.dist-info/licenses/numpy/random/src/philox/LICENSE.md` | 1540 | `322ac46d870c8aeead6c53adcccc839296fb3c8e456eae155081297daf7f8013` |
| `numpy-2.5.4.dist-info/licenses/numpy/random/src/sfc64/LICENSE.md` | 1253 | `28cad82ce1379dc529df30da78ec012d7d0d1d576b03ddcb93388aee53659f59` |
| `numpy-2.5.4.dist-info/licenses/numpy/random/src/splitmix64/LICENSE.md` | 340 | `454ec7350e478e037061850b67395753b425b1cb0a34bbc26290b020bf89d763` |
| `numpy-2.5.4.dist-info/licenses/numpy/_core/include/numpy/libdivide/LICENSE.txt` | 1039 | `d544761558b510866c21f7e8a2d5716fca76e0b98117e3b6b86314db7244d150` |
| `numpy-2.5.4.dist-info/licenses/numpy/_core/src/common/pythoncapi-compat/COPYING` | 704 | `aea41976c720f91bd19725c16916a1ace40eb1ea42620d340e587a5de4bbcea0` |
| `numpy-2.5.4.dist-info/licenses/numpy/_core/src/highway/LICENSE` | 21155 | `d208152e2777ffd0126eacc1bd21c0320d69e4e6b622d21a2a12a47e8ef73763` |
| `numpy-2.5.4.dist-info/licenses/numpy/_core/src/multiarray/dragon4_LICENSE.txt` | 1441 | `b0fd592d4ead563148e3977e7b589169d46a5ef2ff133c755a81af880a3fc919` |
| `numpy-2.5.4.dist-info/licenses/numpy/_core/src/npysort/x86-simd-sort/LICENSE.md` | 1542 | `a732977853530066790c42817087f4829b518dd98d340c916acbfd227e39d3cb` |
| `numpy-2.5.4.dist-info/licenses/numpy/_core/src/umath/svml/LICENSE` | 1573 | `585483905b13d4b42f800c55ba99e89d6e2e33ccd5f503e201c07531d148ff41` |

### onnxruntime 1.31.1

- wheel：`onnxruntime-1.31.1-cp312-cp312-win_amd64.whl`；14888466 字节；SHA-256：`ae8a9a351efda685cc59a66226cdefaa37a126c1d66872ca23a2de9425326130`。
- METADATA：`onnxruntime-1.31.1.dist-info/METADATA`；SHA-256：`2f3c9b07cbbb008caa43327723e11875e3a595eadfb30c9c1abd92163afe878e`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `onnxruntime/LICENSE` | 1094 | `c250d6278f0b47a6439fb7592b08b58a55eb9f535aa49a1db63211c3f982b674` |
| `onnxruntime/ThirdPartyNotices.txt` | 344457 | `c53a76501ef60db6f865f20599f220761201ac4057683acefdab37d861b86622` |

### openpyxl 3.1.5

- wheel：`openpyxl-3.1.5-py2.py3-none-any.whl`；250910 字节；SHA-256：`5282c12b107bffeef825f4617dc029afaf41d0ea60823bbb665ef3079dc79de2`。
- METADATA：`openpyxl-3.1.5.dist-info/METADATA`；SHA-256：`23f80ca9830dd89435da1710f26deda8f81e5409287e74540210c72627a4ad96`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `openpyxl-3.1.5.dist-info/LICENCE.rst` | 1131 | `0c84bb42f5d367e5ebf9fc2dde35b16141df5ee0fdc189250858bc6c5560f69e` |

### packaging 26.3

- wheel：`packaging-26.3-py3-none-any.whl`；129956 字节；SHA-256：`d7193f7c8e4e93f444fde0262bf90af30e16fa0ad0ad44cb553c87339b23cd1c`。
- METADATA：`packaging-26.3.dist-info/METADATA`；SHA-256：`70fdb89fc4d4a9a043bf7372b8972bcc883fddff34ab55e9cf80d73875384763`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `packaging-26.3.dist-info/licenses/LICENSE` | 197 | `cad1ef5bd340d73e074ba614d26f7deaca5c7940c3d8c34852e65c4909686c48` |
| `packaging-26.3.dist-info/licenses/LICENSE.APACHE` | 10174 | `0d542e0c8804e39aa7f37eb00da5a762149dc682d7829451287e11b938e94594` |
| `packaging-26.3.dist-info/licenses/LICENSE.BSD` | 1344 | `b70e7e9b742f1cc6f948b34c16aa39ffece94196364bc88ff0d2180f0028fac5` |

### pillow 13.0.0

- wheel：`pillow-13.0.0-cp312-cp312-win_amd64.whl`；7272166 字节；SHA-256：`ff3fe9eb621fbb9db4c4be33ab946f6bac5f98ab50ca8d3260503653656c961b`。
- METADATA：`pillow-13.0.0.dist-info/METADATA`；SHA-256：`140f39cb31ec9b46109828a6286f034a4848621263d6aab38d2f142083dd06c5`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pillow-13.0.0.dist-info/licenses/LICENSE` | 78481 | `988ffe8ab3480b0f4e9a0ab2702bffd73d9fb6b47198043fb3ba101a62fac236` |

### pillow-heif 1.7.0

- wheel：`pillow_heif-1.7.0-cp312-cp312-win_amd64.whl`；6583574 字节；SHA-256：`bf8e46cfe653a9a43830a7e9993ddf70dcf3877c474b7f1c1e8364d0c85214a5`。
- METADATA：`pillow_heif-1.7.0.dist-info/METADATA`；SHA-256：`5263611fd1c3ce638d708cc4bcfa9c8bafae9e6a204ac49c50d5e509bfb7798a`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pillow_heif-1.7.0.dist-info/licenses/LICENSE.txt` | 1546 | `9e2635f155b00af5a46cb2f2c9b052072ec546d59837ee74efc9cba2cbb83f3d` |
| `pillow_heif-1.7.0.dist-info/licenses/LICENSES_bundled.txt` | 1153 | `5142993de7ede4427c3c74335958198d803ac92ac7a7d0e6705a0eea77cc32b1` |

### playwright 1.62.0

- wheel：`playwright-1.62.0-py3-none-win_amd64.whl`；38164458 字节；SHA-256：`92c0d98ed04eb35af557b709875edba415b1f548bdb22ddb5bb3e1e6c835c2f1`。
- METADATA：`playwright-1.62.0.dist-info/METADATA`；SHA-256：`a1443e21066f73be70ae0f5c21f6c61a830776104052e281ef5559475377071e`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `playwright/driver/LICENSE` | 160552 | `d9c4eeda951d6d08f4aa1316b61aafcf67e6da5f79b18f8edeb56fa6abdc038c` |
| `playwright/driver/package/LICENSE` | 11601 | `45873d00a0dd243596deb4aa23b2493b3d1f0671921bf2538ea431d7380220eb` |
| `playwright/driver/package/NOTICE` | 254 | `6d602191187b35b9b01d2cffa01c8469c2c8d9de8a96f1bf868e0f264f51c81d` |
| `playwright/driver/package/ThirdPartyNotices.txt` | 676 | `a549d329bad8806fe279f0ecae0fc0270dec7e7c2dc8ec10f90e394f7c32b144` |
| `playwright/driver/package/lib/serverRegistry.js.LICENSE` | 18617 | `5cf540fe55a2ba9bcf0eb76e739b454faa8581e2f1a0f777602ef0855534302e` |
| `playwright/driver/package/lib/utilsBundle.js.LICENSE` | 122225 | `57945338cba4878e373646733528017fbe3db1503ec2b431fd30d2a390c70c33` |
| `playwright/driver/package/lib/webp_codec.LICENSE` | 8841 | `995c7ee35aceb7666829b7a501ca89c0864e12b493c1174b155774ab1e03d831` |
| `playwright-1.62.0.dist-info/licenses/LICENSE` | 11399 | `7fab1461b41970ff376f1c9303a637076bfaaeb71cd12dd3a1c44aaf59a1a2b9` |

### protobuf 7.36.2

- wheel：`protobuf-7.36.2-cp310-abi3-win_amd64.whl`；456514 字节；SHA-256：`a300819d441e078a5608c0d3c709796bb548136058fda017ae51d425b44fd353`。
- METADATA：`protobuf-7.36.2.dist-info/METADATA`；SHA-256：`445916389cc3a87d5f815d763192372a17a221339d474cb661523157bf07d61c`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `protobuf-7.36.2.dist-info/LICENSE` | 1732 | `6e5e117324afd944dcf67f36cf329843bc1a92229a8cd9bb573d7a83130fea7d` |

### psutil 7.2.2

- wheel：`psutil-7.2.2-cp37-abi3-win_amd64.whl`；137737 字节；SHA-256：`eb7e81434c8d223ec4a219b5fc1c47d0417b12be7ea866e24fb5ad6e84b3d988`。
- METADATA：`psutil-7.2.2.dist-info/METADATA`；SHA-256：`a263a40220d921d9cb963fc636d34f817aa2eb72c2696e3e3465d088cdb1976b`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `psutil-7.2.2.dist-info/LICENSE` | 1577 | `c7adc4d5d1337a548b967421f1fbe258b93033a0417708fd6f4e38f8ecbceb80` |

### pycparser 3.0

- wheel：`pycparser-3.0-py3-none-any.whl`；48172 字节；SHA-256：`b727414169a36b7d524c1c3e31839a521725078d7b2ff038656844266160a992`。
- METADATA：`pycparser-3.0.dist-info/METADATA`；SHA-256：`f547a60b0ab54cc2f242213d1f87960ad80df7dd5dfeb98d17a444d48bfb6b93`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pycparser-3.0.dist-info/licenses/LICENSE` | 1543 | `0c846399369ea76ddd7b5c44fe6d16497415fcf015f5cbb508c24bf98b81c5b1` |

### pycryptodome 3.23.0

- wheel：`pycryptodome-3.23.0-cp37-abi3-win_amd64.whl`；1799636 字节；SHA-256：`c75b52aacc6c0c260f204cbdd834f76edc9fb0d8e0da9fbf8352ef58202564e2`。
- METADATA：`pycryptodome-3.23.0.dist-info/METADATA`；SHA-256：`3054c7b6ca96dfa8c968571921d169f91ac8ffa63686629d512dd50aa380bff1`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pycryptodome-3.23.0.dist-info/AUTHORS.rst` | 815 | `ac94de284f1522aee4f3e7e301e68af190786b4c8388d1a60cba4a3a1bbe3465` |
| `pycryptodome-3.23.0.dist-info/LICENSE.rst` | 2987 | `60b8958a9ef9b7ec512087b725555372175ed2b02b969f8725b8534fde48acdd` |

### pycryptodomex 3.24.2

- wheel：`pycryptodomex-3.24.2-cp37-abi3-win_amd64.whl`；1825945 字节；SHA-256：`6e912e3a21061bf8f4ce89223cb46f5e98a6b32420d08d770605891a2be266c6`。
- METADATA：`pycryptodomex-3.24.2.dist-info/METADATA`；SHA-256：`d36c022216fe629e21c764ad72d6ee036784b1d9b09509825f10307def02cef9`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pycryptodomex-3.24.2.dist-info/AUTHORS.rst` | 815 | `ac94de284f1522aee4f3e7e301e68af190786b4c8388d1a60cba4a3a1bbe3465` |
| `pycryptodomex-3.24.2.dist-info/LICENSE.rst` | 2987 | `60b8958a9ef9b7ec512087b725555372175ed2b02b969f8725b8534fde48acdd` |

### pydantic 2.13.5

- wheel：`pydantic-2.13.5-py3-none-any.whl`；472589 字节；SHA-256：`346a034f080da3755d8e9cb5e00e8b07de1d39e4f6e2c87d8ab7cafa0b269a73`。
- METADATA：`pydantic-2.13.5.dist-info/METADATA`；SHA-256：`0685830d13647bd6f3f05526043d32a8b2a221d86b53773053d6c52bb17a9c07`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pydantic-2.13.5.dist-info/licenses/LICENSE` | 1129 | `a9e186f3ca16b5eef84318e7a701721351a00cb7b8ae3a4394b67b49e3529ef3` |

### pydantic-core 2.46.5

- wheel：`pydantic_core-2.46.5-cp312-cp312-win_amd64.whl`；2043140 字节；SHA-256：`5e81740c09e310f5aa5cbd3e434a01c154d4bef93241c7877b39f211d2b78ba8`。
- METADATA：`pydantic_core-2.46.5.dist-info/METADATA`；SHA-256：`a193d0a16e9372c99b84b9216e274e28521fe5e5bf7be7b8b11be1c3c50cd9ca`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pydantic_core-2.46.5.dist-info/licenses/LICENSE` | 1101 | `fbe7f615f18d135c07000e5a86325db27f42c7729699ef166ac1f7a3f4586bf4` |

### pyee 13.0.1

- wheel：`pyee-13.0.1-py3-none-any.whl`；15659 字节；SHA-256：`af2f8fede4171ef667dfded53f96e2ed0d6e6bd7ee3bb46437f77e3b57689228`。
- METADATA：`pyee-13.0.1.dist-info/METADATA`；SHA-256：`7512d063d60cb405124a6c5fdd2c688d78a4c6b6841b8eeb00a59474ef59d43c`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pyee-13.0.1.dist-info/licenses/LICENSE` | 1080 | `1ff556ca206b107f10e1c562ae454d3292e0296c3510eb90eb7f114caee32a66` |

### pygments 2.21.0

- wheel：`pygments-2.21.0-py3-none-any.whl`；1250147 字节；SHA-256：`2363c69b61c4a97c838da3b130dcd6468f4848992b21a82f2a63ec34377137d9`。
- METADATA：`pygments-2.21.0.dist-info/METADATA`；SHA-256：`1dde075570136774c706bf0009183a793fe0ee262e4a5590cc6eff8453eedd43`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pygments-2.21.0.dist-info/licenses/AUTHORS` | 11048 | `71a83872ad82f57be692cf827e048e2cd51d45169cfa1ea3f28706d97a872c0f` |
| `pygments-2.21.0.dist-info/licenses/LICENSE` | 1331 | `a9d66f1d526df02e29dce73436d34e56e8632f46c275bbdffc70569e882f9f17` |

### pymupdf 2.0

- wheel：`pymupdf-2.0-cp311-abi3-win_amd64.whl`；62998345 字节；SHA-256：`f59f009b1586d56882739189cd3a4f0240efbfae28ebf268a3763ed9a2006270`。
- METADATA：`pymupdf-2.0.dist-info/METADATA`；SHA-256：`a8478562648e475b8a3a5bb7c78f510be197702b495f2b9574259b72b6cbe88f`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pymupdf-2.0.dist-info/COPYING` | 64 | `40e60697600535eabfb5ae05f72829d88cfe8d02dd4792f5a754f6f51dabe55b` |

### pymupdf-layout 2.0

- wheel：`pymupdf_layout-2.0-py3-none-any.whl`；927 字节；SHA-256：`03ac486c796839eae5c46e910364ad524fb1e83c7dc34553e8e704939d0236a7`。
- METADATA：`pymupdf_layout-2.0.dist-info/METADATA`；SHA-256：`caab5392cab320ff18dd35c118238cc78632959f74ca1c4a31509c66a4e149a7`。

按本批规则未发现单独声明文件候选；参见 L-04/L-05。

### pymupdf4llm 2.0

- wheel：`pymupdf4llm-2.0-py3-none-any.whl`；904 字节；SHA-256：`43d4b4a2d0bf8b9b4d7f21a48875ef0016018dbad6677ef6b01ef2b0f6e392dd`。
- METADATA：`pymupdf4llm-2.0.dist-info/METADATA`；SHA-256：`40d2b7a511bdb92356b000b5f2bba0082235107724ccfb70f107cdbfe6777964`。

按本批规则未发现单独声明文件候选；参见 L-04/L-05。

### pyside6 6.11.2

- wheel：`pyside6-6.11.2-cp310-abi3-win_amd64.whl`；578382 字节；SHA-256：`3201d67e3c10be2eaedd3910ff0f02351eca7e88c95a291cde5e7f2f55ef207f`。
- METADATA：`pyside6-6.11.2.dist-info/METADATA`；SHA-256：`bddd6d1e6f840de4ecf6464c1afe885491c76d1081c72ce30744deaa74949276`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pyside6-6.11.2.dist-info/licenses/LicenseRef-Qt-Commercial.txt` | 470 | `4f54763ac0fe2abd8f7f8d8fe370a94a08ebf84786aa0b91045bd6628deb08a3` |

### pyside6-addons 6.11.2

- wheel：`pyside6_addons-6.11.2-cp310-abi3-win_amd64.whl`；168208836 字节；SHA-256：`f449ea4431da20e7b86752cca8d166f93434516fe417f981c27e5f8e1b554407`。
- METADATA：`pyside6_addons-6.11.2.dist-info/METADATA`；SHA-256：`6c14f94cb03f754a3d8e9ada4d726dbc08aff04d4f0b4377483f9921aa646952`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pyside6_addons-6.11.2.dist-info/licenses/LicenseRef-Qt-Commercial.txt` | 470 | `4f54763ac0fe2abd8f7f8d8fe370a94a08ebf84786aa0b91045bd6628deb08a3` |

### pyside6-essentials 6.11.2

- wheel：`pyside6_essentials-6.11.2-cp310-abi3-win_amd64.whl`；76913043 字节；SHA-256：`c8a29def77032773a30879f7f24415b5395ad08592d147c170824ef4c735dfc1`。
- METADATA：`pyside6_essentials-6.11.2.dist-info/METADATA`；SHA-256：`a9bdd4937ee837eb46e0c38f9c0ab6c59a6f788d711b96b63c726247ca7a2379`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pyside6_essentials-6.11.2.dist-info/licenses/LicenseRef-Qt-Commercial.txt` | 470 | `4f54763ac0fe2abd8f7f8d8fe370a94a08ebf84786aa0b91045bd6628deb08a3` |

### python-docx 1.2.0

- wheel：`python_docx-1.2.0-py3-none-any.whl`；252987 字节；SHA-256：`3fd478f3250fbbbfd3b94fe1e985955737c145627498896a8a6bf81f4baf66c7`。
- METADATA：`python_docx-1.2.0.dist-info/METADATA`；SHA-256：`4c4cc819ebe6de4aca44daccfd3f9173e6f46d9ed900ad1c388ff9efb7b6b1d7`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `python_docx-1.2.0.dist-info/licenses/LICENSE` | 1104 | `7652f271e46d0d533e9dc463f3b5fcbdcacf4d6a9c8d6b554d15efd0f37f6132` |

### pywin32 312

- wheel：`pywin32-312-cp312-cp312-win_amd64.whl`；6914841 字节；SHA-256：`b457f6d628a47e8a7346ce22acb7e1a46a4a78b52e1d17e1af56871bd19a93bc`。
- METADATA：`pywin32-312.dist-info/METADATA`；SHA-256：`77f53e90408dd3bdcf5f73a20d6548504313dee2ad34f8b3794b2202583a84b1`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `adodbapi/license.txt` | 26925 | `5ea2f23c7f00c3006bacf267183e816d8d4b6dc95ea57a4ddb0ff81de6d8719e` |
| `pythonwin/License.txt` | 1541 | `a74d826efb242db087b850348e20abbfd591b51e2081f2048735290913872924` |
| `pythonwin/Scintilla-License.txt` | 873 | `57ec79bbeab4fd1cf7460a7ad450d2ab01471810459aeae9e75e4c66b472095f` |
| `pythonwin/pywin/idle/LICENSE.txt` | 12540 | `a0fa1e7b8a4230055685e796548ac084a6c0eea395294574093bba72efd9191b` |
| `pywin32-312.dist-info/licenses/adodbapi/license.txt` | 26925 | `5ea2f23c7f00c3006bacf267183e816d8d4b6dc95ea57a4ddb0ff81de6d8719e` |
| `pywin32-312.dist-info/licenses/com/License.txt` | 1570 | `fad39c18fc3825fa278db1c86fd52cf88d7c525b3c2fbf7817fa383cbae4d423` |
| `pywin32-312.dist-info/licenses/com/win32comext/mapi/src/MAPIStubLibrary/LICENSE` | 1087 | `1c4cf44d2fb8bf2d10214d6da80cc9e05502824cc4460f35be4c7bcb4cde53da` |
| `pywin32-312.dist-info/licenses/isapi/README.txt` | 330 | `41383bcc95edb8138d37077ae54bfdcbd2a3b77bf745a8529a9c161146e22303` |
| `pywin32-312.dist-info/licenses/pythonwin/License.txt` | 1541 | `a74d826efb242db087b850348e20abbfd591b51e2081f2048735290913872924` |
| `pywin32-312.dist-info/licenses/pythonwin/Scintilla/License.txt` | 873 | `57ec79bbeab4fd1cf7460a7ad450d2ab01471810459aeae9e75e4c66b472095f` |
| `pywin32-312.dist-info/licenses/pythonwin/pywin/idle/LICENSE.txt` | 12540 | `a0fa1e7b8a4230055685e796548ac084a6c0eea395294574093bba72efd9191b` |
| `pywin32-312.dist-info/licenses/win32/License.txt` | 1541 | `a74d826efb242db087b850348e20abbfd591b51e2081f2048735290913872924` |
| `win32/License.txt` | 1541 | `a74d826efb242db087b850348e20abbfd591b51e2081f2048735290913872924` |
| `win32com/License.txt` | 1570 | `fad39c18fc3825fa278db1c86fd52cf88d7c525b3c2fbf7817fa383cbae4d423` |
| `win32comext/License.txt` | 1570 | `fad39c18fc3825fa278db1c86fd52cf88d7c525b3c2fbf7817fa383cbae4d423` |
| `win32comext/mapi/MAPIStubLibrary-License.txt` | 1087 | `1c4cf44d2fb8bf2d10214d6da80cc9e05502824cc4460f35be4c7bcb4cde53da` |
| `win32comext/mapi/NOTICE.md` | 476 | `dedf997c8f5568a0e0aff57d009f501226ea30c401323d67912b6a8f8735a825` |

### pyyaml 6.0.3

- wheel：`pyyaml-6.0.3-cp312-cp312-win_amd64.whl`；154003 字节；SHA-256：`5fcd34e47f6e0b794d17de1b4ff496c00986e1c83f7ab2fb8fcfe9616ff7477b`。
- METADATA：`pyyaml-6.0.3.dist-info/METADATA`；SHA-256：`847a701020334386852b6e07bad1053cb0ce3da9ee1846e7e9d02b24e8bb3f8d`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pyyaml-6.0.3.dist-info/licenses/LICENSE` | 1101 | `8d3928f9dc4490fd635707cb88eb26bd764102a7282954307d3e5167a577e8a4` |

### pyzipper 0.4.0

- wheel：`pyzipper-0.4.0-py3-none-any.whl`；36643 字节；SHA-256：`aa7b8a0fe741d67aac36ead85f6e735af107b72f84e0775f2ed565fc0d3a2f02`。
- METADATA：`pyzipper-0.4.0.dist-info/METADATA`；SHA-256：`2f9c5a8174b6d370dc3991c093333cbea3b2415f70ecaf57745f7a8dd70edd7f`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `pyzipper-0.4.0.dist-info/licenses/AUTHORS.rst` | 178 | `a44d18a6476e2079baa2b28c3cb1cd95779463bf97434471e9566cc7c8ba6d68` |
| `pyzipper-0.4.0.dist-info/licenses/LICENSE` | 1071 | `a61b10433d33778e1fe918492991aa4111c2ab0f7370adeb083c4e079941338d` |
| `pyzipper-0.4.0.dist-info/licenses/LICENSE.python` | 14258 | `bff9147e9e26fee7201bca8cd46147713c4f5e10a73b87af160a43b118f62dce` |

### qrcode 8.2

- wheel：`qrcode-8.2-py3-none-any.whl`；45986 字节；SHA-256：`16e64e0716c14960108e85d853062c9e8bba5ca8252c0b4d0231b9df4060ff4f`。
- METADATA：`qrcode-8.2.dist-info/METADATA`；SHA-256：`3a8f1be6da9428b97806292d05e3148264b9053c22e79894918b670e930afc36`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `qrcode-8.2.dist-info/LICENSE` | 2143 | `40dfb903c94ee3f789500131311186548ecba5cefd3557623d7700e2522ab994` |

### requests 2.34.2

- wheel：`requests-2.34.2-py3-none-any.whl`；73075 字节；SHA-256：`2a0d60c172f83ac6ab31e4554906c0f3b3588d37b5cb939b1c061f4907e278e0`。
- METADATA：`requests-2.34.2.dist-info/METADATA`；SHA-256：`8c384ba3e979480faae2859d3c5e6c1276dd2c3616e322e124d52c8cfc556f27`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `requests-2.34.2.dist-info/licenses/LICENSE` | 10142 | `09e8a9bcec8067104652c168685ab0931e7868f9c8284b66f5ae6edae5f1130b` |
| `requests-2.34.2.dist-info/licenses/NOTICE` | 38 | `f5110972dedad2b4e9d314518daf3b7d72d6e02e499acd802181de6f74571dcc` |

### rich 15.0.0

- wheel：`rich-15.0.0-py3-none-any.whl`；310654 字节；SHA-256：`33bd4ef74232fb73fe9279a257718407f169c09b78a87ad3d296f548e27de0bb`。
- METADATA：`rich-15.0.0.dist-info/METADATA`；SHA-256：`fad34fc603fac4481bf81f8dd629492fc302c0ec31909c86644751512afb2e3b`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `rich-15.0.0.dist-info/licenses/LICENSE` | 1056 | `deed7c17a4318158190a3ea239cc879a5a50271cebb98ae7025f48fbe58dca15` |

### send2trash 2.2.0

- wheel：`send2trash-2.2.0-py3-none-any.whl`；17436 字节；SHA-256：`7f540296d59744fbf2f88b0d6f3a484af78c94d3c20e0875a4d5eed61aef037c`。
- METADATA：`send2trash-2.2.0.dist-info/METADATA`；SHA-256：`7f49c5f56d227befc6836dbc5b0d8025c4684358bd2f67b8e9f1abee6607a7b8`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `send2trash-2.2.0.dist-info/licenses/LICENSE` | 1494 | `009bb8c8b927ef0bbf4b943179cc27c04345e558236e8b9faf4230333b445123` |

### shiboken6 6.11.2

- wheel：`shiboken6-6.11.2-cp310-abi3-win_amd64.whl`；1226578 字节；SHA-256：`6ab0eba1c904455df621f9a6df3ca2bb896bab8670572d2bc4e37804ae91f19a`。
- METADATA：`shiboken6-6.11.2.dist-info/METADATA`；SHA-256：`d118511674eb858e7e0666fae0de10ac79ae31800ad1215ad57285953d4ad241`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `shiboken6-6.11.2.dist-info/licenses/LicenseRef-Qt-Commercial.txt` | 470 | `4f54763ac0fe2abd8f7f8d8fe370a94a08ebf84786aa0b91045bd6628deb08a3` |

### soupsieve 2.9.2

- wheel：`soupsieve-2.9.2-py3-none-any.whl`；37370 字节；SHA-256：`8089a26fd974ca7a1f30276d3d8492ab266ab15af581642dfe8aa162e0c1c823`。
- METADATA：`soupsieve-2.9.2.dist-info/METADATA`；SHA-256：`25ade6580817381657a42b7c18aaa903223eb696401be3eea9850d3d4a1af182`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `soupsieve-2.9.2.dist-info/licenses/LICENSE.md` | 1096 | `76a0acdb98c3a63681e20b6f096699ef8cad5fb35d56eef8387e0fa71d797a9a` |

### tabulate 0.10.0

- wheel：`tabulate-0.10.0-py3-none-any.whl`；39814 字节；SHA-256：`f0b0622e567335c8fabaaa659f1b33bcb6ddfe2e496071b743aa113f8774f2d3`。
- METADATA：`tabulate-0.10.0.dist-info/METADATA`；SHA-256：`38dfc6db689745ff4c3890b3c30ef7e5d0b156fdbeeb765b9027fd917043d84b`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `tabulate-0.10.0.dist-info/licenses/LICENSE` | 1080 | `cdfab50d37d8ead06468fb76a3abafcd05c16749ec8a18eebfa50fd48c7cb2d2` |

### typing-extensions 4.16.0

- wheel：`typing_extensions-4.16.0-py3-none-any.whl`；45571 字节；SHA-256：`481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8`。
- METADATA：`typing_extensions-4.16.0.dist-info/METADATA`；SHA-256：`b05084ca1d50879865178d9fff9fabeab61bdfb1f361bfbde95421ffc8f9be46`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `typing_extensions-4.16.0.dist-info/licenses/LICENSE` | 13936 | `3b2f81fe21d181c499c59a256c8e1968455d6689d269aa85373bfb6af41da3bf` |

### typing-inspection 0.4.4

- wheel：`typing_inspection-0.4.4-py3-none-any.whl`；14750 字节；SHA-256：`65b8397ba37ccbce054456aaccddfc91e6e3083c92824df348d96ca832f3f147`。
- METADATA：`typing_inspection-0.4.4.dist-info/METADATA`；SHA-256：`bad3d9e6342ef6750cf5128ec942327b8bebdce0b6e4d6f67cb15b27ae5118da`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `typing_inspection-0.4.4.dist-info/licenses/LICENSE` | 1090 | `804b59b25f2c31bd278f9202a19ae49a3945aa2664387e2d0a128c7cacc61ec3` |

### urllib3 2.7.0

- wheel：`urllib3-2.7.0-py3-none-any.whl`；131087 字节；SHA-256：`9fb4c81ebbb1ce9531cce37674bbc6f1360472bc18ca9a553ede278ef7276897`。
- METADATA：`urllib3-2.7.0.dist-info/METADATA`；SHA-256：`66147856d30bbb6bed01c6ce3326d0f48d84ed5f286ac177633a1486b82eace5`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `urllib3-2.7.0.dist-info/licenses/LICENSE.txt` | 1093 | `130e3a64d5fdd5d096a752694634a7d9df284469de86e5732100268041e3d686` |

### websocket-client 1.9.2

- wheel：`websocket_client-1.9.2-py3-none-any.whl`；95786 字节；SHA-256：`e1a673830a9c7bfa47b1cd3d5e4178f4c9651d80a4eab02c9c23a1c3ec6250ce`。
- METADATA：`websocket_client-1.9.2.dist-info/METADATA`；SHA-256：`4a97c326e009bd602e900d0059912bc57c56b5fa1129f6198d10533b6e89450c`。

| wheel 内声明关联文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `websocket_client-1.9.2.dist-info/licenses/LICENSE` | 11339 | `14214b7bbb6952ada76afea206b6c393f2563d4e7678be0232e1a1d216716679` |

## 复核与边界

执行：python -X utf8 -B _smoking/security5_20261130_licenses/inventory_wheels.py；纯标准库静态解析 dependency_lock.py 的字面量，逐个校验缓存并用 ZIP API 读有界元数据/声明文件，不执行任何包初始化。

完整性复核独立重新读取 ZIP 与目标文件：57 个 wheel、114 个候选、88 条声明关联，且114个候选与既有隔离venv内的对应文件逐字节一致；结果见本批 verification_result.json。此处检查证明证据未抄错，不证明许可义务已经履行。生产源码、固定清单、解释器和真实数据均未修改，隔离缓存保留供后续审查；不尝试删除此前被自动审批拒绝的目录。
