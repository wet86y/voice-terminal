//! PNG（便携式网络图片）使用成熟编解码库；拼图保持旧版像素几何与采样口径。
use std::{io::Cursor, sync::Arc};

pub fn encode(rgb: &[u8], width: usize, height: usize) -> Result<Arc<[u8]>, String> {
    if rgb.len() != width * height * 3 {
        return Err("观察图片像素长度无效".into());
    }
    let mut bytes = Vec::new();
    {
        let mut encoder = png::Encoder::new(&mut bytes, width as u32, height as u32);
        encoder.set_color(png::ColorType::Rgb);
        encoder.set_depth(png::BitDepth::Eight);
        encoder.set_deflate_compression(png::DeflateCompression::Level(1));
        encoder.set_filter(png::Filter::NoFilter);
        let mut writer = encoder
            .write_header()
            .map_err(|e| format!("观察图片编码失败：{e}"))?;
        writer
            .write_image_data(rgb)
            .map_err(|e| format!("观察图片编码失败：{e}"))?;
        writer
            .finish()
            .map_err(|e| format!("观察图片封装失败：{e}"))?;
    }
    Ok(bytes.into())
}

pub fn decode(bytes: &[u8], width: usize, height: usize) -> Result<Vec<u8>, String> {
    let mut decoder = png::Decoder::new(Cursor::new(bytes));
    decoder.set_limits(png::Limits {
        bytes: width * height * 6 + 1024 * 1024,
    });
    let mut reader = decoder
        .read_info()
        .map_err(|e| format!("观察原图不可读取：{e}"))?;
    let info = reader.info();
    if info.width as usize != width
        || info.height as usize != height
        || info.color_type != png::ColorType::Rgb
        || info.bit_depth != png::BitDepth::Eight
    {
        return Err("观察原图尺寸或颜色格式无效".into());
    }
    if reader.output_buffer_size() != Some(width * height * 3) {
        return Err("观察原图解码大小无效".into());
    }
    let mut rgb = vec![0; width * height * 3];
    reader
        .next_frame(&mut rgb)
        .map_err(|e| format!("观察原图解码失败：{e}"))?;
    Ok(rgb)
}

pub fn compose(images: &[Arc<[u8]>], width: usize, height: usize) -> Result<Arc<[u8]>, String> {
    if images.len() == 1 { return Ok(images[0].clone()); }
    encode(&compose_rgb(images, width, height)?, width, height)
}

fn compose_rgb(images: &[Arc<[u8]>], width: usize, height: usize) -> Result<Vec<u8>, String> {
    if images.is_empty() || images.len() > 4 {
        return Err("观察拼图帧数无效".into());
    }
    if images.len() == 1 {
        return decode(&images[0], width, height);
    }
    let mut rgb = vec![0; width * height * 3];
    let rows = if images.len() > 2 { 2 } else { 1 };
    let cell_w = width / 2;
    let cell_h = height / rows;
    let scale = (cell_w as f64 / width as f64).min(cell_h as f64 / height as f64);
    let w = (width as f64 * scale).floor() as usize;
    let h = (height as f64 * scale).floor() as usize;
    for (index, image) in images.iter().enumerate() {
        let source = decode(image, width, height)?;
        let left = index % 2 * cell_w + (cell_w - w) / 2;
        let top = index / 2 * cell_h + (cell_h - h) / 2;
        for y in 0..h {
            for x in 0..w {
                let s = (((y as f64 / scale).floor() as usize) * width
                    + (x as f64 / scale).floor() as usize)
                    * 3;
                let d = ((top + y) * width + left + x) * 3;
                rgb[d..d + 3].copy_from_slice(&source[s..s + 3]);
            }
        }
    }
    Ok(rgb)
}
