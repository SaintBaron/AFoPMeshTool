//! pp_ooz - Oodle LZ (Kraken / Mermaid / Selkie / Leviathan / LZNA / Bitknit) decompression for
//! Pandora Paint, exposed as a plain C function so Python can call it through ctypes (no Python
//! ABI dependency: one library per OS works with every Python version and with frozen builds).
//!
//! The decoding itself is the `oozextract` crate (MIT), a safe-Rust port of the open-source ooz
//! decoder. No RAD/Epic code is involved.

use std::panic::{catch_unwind, AssertUnwindSafe};
use std::slice;

/// Decompress `src_len` bytes at `src` into exactly `dst_len` bytes at `dst`.
///
/// Returns `dst_len` on success, or a negative code:
///   -1  null pointer argument
///   -2  the data didn't decode (corrupt / not Oodle LZ)
///   -3  decoded, but to a different length than `dst_len`
///   -4  the decoder panicked (caught; nothing unwinds into the caller)
///
/// # Safety
/// `src` must be readable for `src_len` bytes and `dst` writable for `dst_len` bytes. Unlike the
/// C ooz decoder, nothing is written outside `dst[..dst_len]`, so no padding is needed.
#[no_mangle]
pub unsafe extern "C" fn pp_ooz_decompress(
    src: *const u8,
    src_len: usize,
    dst: *mut u8,
    dst_len: usize,
) -> i64 {
    if (src.is_null() && src_len != 0) || (dst.is_null() && dst_len != 0) {
        return -1;
    }
    let input: &[u8] = if src_len == 0 { &[] } else { slice::from_raw_parts(src, src_len) };
    let output: &mut [u8] = if dst_len == 0 { &mut [] } else { slice::from_raw_parts_mut(dst, dst_len) };
    match catch_unwind(AssertUnwindSafe(|| {
        oozextract::Extractor::new().read_from_slice(input, output)
    })) {
        Ok(Ok(n)) if n == dst_len => dst_len as i64,
        Ok(Ok(_)) => -3,
        Ok(Err(_)) => -2,
        Err(_) => -4,
    }
}

/// ABI version of this library (bumped if pp_ooz_decompress ever changes signature).
#[no_mangle]
pub extern "C" fn pp_ooz_abi() -> u32 {
    1
}
