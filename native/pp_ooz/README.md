# pp_ooz

Pandora Paint's Oodle LZ decoder. Avatar: Frontiers of Pandora compresses its archive pages with
Oodle; this small native library decompresses them on every OS, so Pandora Paint needs neither
RAD/Epic's `oo2core` DLL nor a download.

- `src/lib.rs` is a plain C ABI (`pp_ooz_decompress`, `pp_ooz_abi`) that Python loads with
  `ctypes` (`game_source._PpOozOodle`). No Python ABI is involved, so one build per OS works with
  every Python version and with the frozen app.
- The decoding is the [`oozextract`](https://github.com/lvlvllvlvllvlvl/oozextract) crate
  (MIT), a safe-Rust port of the open-source ooz decoder: Kraken, Mermaid, Selkie, Leviathan,
  LZNA and Bitknit. It never writes outside the output buffer and returns an error code on bad
  data (panics are caught too).

Build: `cargo build --release --locked` -> `target/release/libpp_ooz.so` / `pp_ooz.dll` /
`libpp_ooz.dylib`. CI does this on each platform and bundles the result.

## Licences

`pp_ooz` itself is MIT. Its dependencies are all permissive: `oozextract` is MIT (as declared in
its crate metadata; the crate ships no separate licence file), and everything it pulls in is MIT,
Apache-2.0, Zlib or Unlicense (dual-licensed in most cases). Run
`cargo metadata --format-version 1` to list them.
