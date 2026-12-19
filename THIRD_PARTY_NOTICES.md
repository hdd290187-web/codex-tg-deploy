# Third-party notices · 第三方声明

The [MIT License](LICENSE) covers this project’s own work. The notices below apply to the respective upstream materials and separately installed software. Vendor names identify sources and do not imply endorsement.

本项目自有内容采用 [MIT 许可证](LICENSE)。以下声明分别适用于对应的上游素材或独立安装的软件。厂商名称仅用于说明来源，不代表厂商背书。

## Inline icons · 内嵌图标

The [Deployment Center template at revision 3b5c313](https://github.com/hdd290187-web/codex-tg-deploy/blob/3b5c31342b465761321219bfbce16b7967db15cf/deployment-center/codex_deploy/templates/index.html) includes inline SVG geometry matching Feather’s [upload](https://github.com/feathericons/feather/blob/v4.29.2/icons/upload.svg) and [chevron-down](https://github.com/feathericons/feather/blob/v4.29.2/icons/chevron-down.svg) icons. Keep the following [Feather notice](https://github.com/feathericons/feather/blob/v4.29.2/LICENSE) with copies containing that artwork. The CSS font stack selects fonts available on the device.

提交 `3b5c313` 的部署中心模板中的上传和向下折叠图标与 Feather 对应图标的 SVG 几何数据一致。分发含这些图形的副本时请保留以下上游声明。样式表按设备可用情况选用字体。

```text
The MIT License (MIT)

Copyright (c) 2013-2023 Cole Bemis

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Dependencies · 依赖

The [Gateway](gateway/requirements.lock), [Deployment Center](requirements-center.lock), [alternate center requirements](deployment-center/requirements.txt) and development tools (`requirements-dev.lock` in the source tree only) declare versions separately. The table groups the package licenses checked on 2026-12-18. It covers explicit requirements. Different target systems, optional tools and transitive dependencies can add components and notices.

网关、部署中心、另一份部署中心依赖文件及开发工具分别声明版本。开发依赖锁 `requirements-dev.lock` 仅随完整源码提供。下表按 2026-12-18 核对的显式依赖划分许可。不同平台、可选工具和间接依赖可能带来额外组件及声明。

| License / 许可 | Packages / 包名 |
| --- | --- |
| MIT | `annotated-types`, `anyio`, `argon2-cffi`, `fastapi`, `h11`, `mypy`, `pydantic`, `pydantic-core`, `pytest`, `pytest-cov`, `ruff`, `tomli`, `tomlkit`, `typing-inspection` |
| MIT AND PSF-2.0 | `exceptiongroup` |
| MIT-0 | `cffi` |
| BSD-3-Clause | `httpcore`, `httpx`, `httpx2`, `idna`, `Jinja2`, `pycparser`, `uvicorn` |
| Apache-2.0 | `coverage`, `openai-codex`, `openai-codex-cli-bin`, `opentelemetry-api`, `pytest-asyncio`, `python-multipart` |
| Apache-2.0 OR BSD-3-Clause | `cryptography` |
| Apache-2.0 OR BSD-2-Clause | `packaging` |
| MPL-2.0 | `certifi` |
| PSF-2.0 | `typing-extensions` |

The `exceptiongroup` license file includes the MIT license and a Python Software Foundation License v2 notice for adapted CPython code. Keep both notices when redistributing that code.

`exceptiongroup` 的许可文件包含 MIT 许可及适用于所改编 CPython 代码的 Python 软件基金会 v2 许可声明。再分发相关代码时请同时保留两项声明。

## Distribution boundaries · 分发边界

- The [Gateway archive builder](release-tools/release.py) copies project files, the MIT license, [Gateway notices](gateway/THIRD_PARTY_NOTICES.md) and a requirements list. The [installer](installer/install.sh) and [component resolver](deployment-center/codex_deploy/services/component_sync/upstream.py) obtain software separately. A manifest records versions and hashes. Verifying a download does not confer redistribution rights.
- The [Codex SDK](https://pypi.org/pypi/openai-codex/0.173.0/json) and [CLI package](https://pypi.org/pypi/openai-codex-cli-bin/0.173.0/json) declare Apache-2.0 for the referenced versions. For redistribution, review the matching upstream [license](https://github.com/openai/codex/blob/rust-v0.173.0/LICENSE), [NOTICE](https://github.com/openai/codex/blob/rust-v0.173.0/NOTICE) and all bundled components. The installed version may differ from the lock when a separate component manifest selects it.
- Claude Code is obtained separately. See [Anthropic’s license statement](https://github.com/anthropics/claude-code/blob/main/LICENSE.md) and [applicable terms](https://code.claude.com/docs/en/legal-and-compliance). The Gateway communicates with the [Telegram Bot API](https://core.telegram.org/bots/api). Service access, account rights and trademarks remain subject to their respective providers’ terms.
- Before distributing an image, wheel cache, binary or modified bundle, inventory its actual contents, check redistribution rights, retain required license texts, notices and modification records, and meet applicable source obligations. Check tools and embedded libraries as well as top-level packages.

网关打包脚本复制项目文件、MIT 许可证、[网关分发说明](gateway/THIRD_PARTY_NOTICES.md)和依赖清单，安装器和组件解析器另行获取所需软件。清单中的版本和哈希用于核验下载，不能据此推定有权再分发。上表所列 Codex 包的对应版本声明 Apache-2.0，独立组件清单可能选择其他版本。再分发时须逐版本核对许可、NOTICE 和内含组件。Claude Code 单独获取，适用 Anthropic 的相应条款。网关调用 Telegram Bot API，服务访问、账号权利和商标仍受各提供方条款约束。

分发镜像、wheel 缓存、二进制或修改后的软件包前，请按实际内容清点工具、依赖和内嵌库，确认分发权限，保留要求的许可、声明及修改记录，并履行适用的源码提供义务。
