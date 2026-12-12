# Third-party notices

## epoc-image-tools `mbmconv.py`

- File: `psionlink/_vendor/mbmconv.py`.
- Source: `Tools/mbmconv.py` from <https://github.com/zxosg/epoc-image-tools>.
- Version: commit `750e92b895b619f930b7bb3ab2c63fb78f8ae7f4`.
- SHA-256: `8f8bbed13f389fab742fedd291a29dbf6847861863164361cbee504ad3b0ee1b`.
- The file is vendored **unmodified**. Psion Link reaches it only through
  `psionlink/images.py`.

The upstream license text is also stored in
`psionlink/_vendor/LICENSE.epoc-image-tools`:

```
MIT License

Copyright (c) 2026 zxosg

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

## epoc-image-tools MBM Studio (`mbm_gui.py`)

`psionlink/gui.py` adapts the format-label table and the preview/zoom
approach from `Tools/mbm_gui.py` in the same repository and commit (same MIT
license and copyright as above). The file is not vendored; the Psion Link GUI
is otherwise independent code.

## Pillow

The optional `image` extra installs [Pillow](https://python-pillow.org/), which
is distributed separately under its own license. It is not vendored.
