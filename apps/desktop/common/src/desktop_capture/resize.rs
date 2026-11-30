//! 桌面复制帧在显存中缩放；每个采集段复用输入、画布和读回纹理。
use crate::native_screen::{OBSERVATION_HEIGHT as HEIGHT, OBSERVATION_WIDTH as WIDTH};
use windows::{
    core::{s, Error, Result},
    Win32::Graphics::{Direct3D::Fxc::D3DCompile, Direct3D11::*, Dxgi::Common::*},
};

pub(super) struct DesktopCanvas {
    context: ID3D11DeviceContext,
    input: ID3D11Texture2D,
    output: ID3D11Texture2D,
    staging: ID3D11Texture2D,
    size: (u32, u32),
    crop: [u32;4],
}

fn texture(device: &ID3D11Device, desc: &D3D11_TEXTURE2D_DESC) -> Result<ID3D11Texture2D> {
    let mut result = None;
    unsafe {
        device.CreateTexture2D(desc, None, Some(&mut result))?;
    }
    result.ok_or_else(Error::empty)
}

impl DesktopCanvas {
    #[cfg(test)]
    pub(super) fn new(
        device: &ID3D11Device,
        context: ID3D11DeviceContext,
        width: u32,
        height: u32,
    ) -> Result<Self> {
        Self::for_region(device,context,width,height,[0,0,width,height])
    }

    pub(super) fn for_region(device: &ID3D11Device, context: ID3D11DeviceContext,
        width: u32, height: u32, crop: [u32;4]) -> Result<Self> {
        let mut desc = D3D11_TEXTURE2D_DESC {
            Width: crop[2]-crop[0],
            Height: crop[3]-crop[1],
            Format: DXGI_FORMAT_B8G8R8A8_UNORM,
            MipLevels: 1,
            ArraySize: 1,
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            BindFlags: D3D11_BIND_SHADER_RESOURCE.0 as u32,
            ..Default::default()
        };
        let input = texture(device, &desc)?;
        desc.Width = WIDTH as u32;
        desc.Height = HEIGHT as u32;
        desc.Format = DXGI_FORMAT_R32_UINT;
        desc.BindFlags = D3D11_BIND_UNORDERED_ACCESS.0 as u32;
        let output = texture(device, &desc)?;
        desc.Usage = D3D11_USAGE_STAGING;
        desc.BindFlags = 0;
        desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
        let staging = texture(device, &desc)?;

        let source = include_bytes!("resize.hlsl");
        let mut bytecode = None;
        let mut shader = None;
        let mut srv = None;
        let mut uav = None;
        // 当前上下文由本次桌面复制独占。绑定对象在上下文释放时一并回收。
        unsafe {
            D3DCompile(
                source.as_ptr().cast(),
                source.len(),
                None,
                None,
                None,
                s!("resize"),
                s!("cs_5_0"),
                0,
                0,
                &mut bytecode,
                None,
            )?;
            let bytecode = bytecode.ok_or_else(Error::empty)?;
            let bytes = std::slice::from_raw_parts(
                bytecode.GetBufferPointer().cast(),
                bytecode.GetBufferSize(),
            );
            device.CreateComputeShader(bytes, None, Some(&mut shader))?;
            device.CreateShaderResourceView(&input, None, Some(&mut srv))?;
            device.CreateUnorderedAccessView(&output, None, Some(&mut uav))?;
            context.CSSetShader(shader.as_ref(), None);
            context.CSSetShaderResources(0, Some(&[srv]));
            context.CSSetUnorderedAccessViews(0, 1, Some(&uav), None);
        }
        Ok(Self {
            context,
            input,
            output,
            staging,
            size: (width, height), crop,
        })
    }

    pub(super) fn copy_input(&self, source: &ID3D11Texture2D) -> Result<()> {
        let mut desc = D3D11_TEXTURE2D_DESC::default();
        unsafe {
            source.GetDesc(&mut desc);
        }
        if (desc.Width, desc.Height) != self.size || desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM {
            return Err(Error::new(
                windows::Win32::Foundation::E_FAIL,
                "桌面复制帧格式或尺寸已变化",
            ));
        }
        unsafe {
            let [left,top,right,bottom] = self.crop;
            let region = D3D11_BOX { left,top,right,bottom,front:0,back:1 };
            self.context.CopySubresourceRegion(&self.input,0,0,0,0,source,0,Some(&region));
        }
        Ok(())
    }

    pub(super) fn read(&self) -> Result<Vec<u8>> {
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        let mut rgb = Vec::with_capacity(WIDTH * HEIGHT * 3);
        unsafe {
            self.context
                .Dispatch(WIDTH.div_ceil(8) as u32, HEIGHT.div_ceil(8) as u32, 1);
            self.context.CopyResource(&self.staging, &self.output);
            self.context
                .Map(&self.staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))?;
            // 映射的是本模块创建的固定尺寸单层 32 位纹理。行跨度含驱动填充。
            for y in 0..HEIGHT {
                let start = mapped.pData.cast::<u8>().add(y * mapped.RowPitch as usize);
                for pixel in std::slice::from_raw_parts(start, WIDTH * 4).chunks_exact(4) {
                    rgb.extend_from_slice(&pixel[..3]);
                }
            }
            self.context.Unmap(&self.staging, 0);
        }
        Ok(rgb)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::Win32::{Foundation::HMODULE, Graphics::Direct3D::D3D_DRIVER_TYPE_WARP};

    #[test]
    fn desktop_observation_downsamples_stripes_and_pads_without_reading_the_user_screen() {
        let (mut device, mut context) = (None, None);
        unsafe {
            D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_WARP,
                HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None,
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )
            .unwrap();
        }
        let device = device.unwrap();
        let (w, h) = (2100, 600);
        let canvas = DesktopCanvas::new(&device, context.unwrap(), w, h).unwrap();
        let input = [0u8, 0, 255, 255, 255, 0, 0, 255].repeat((w * h / 2) as usize);
        let desc = D3D11_TEXTURE2D_DESC {
            Width: w,
            Height: h,
            Format: DXGI_FORMAT_B8G8R8A8_UNORM,
            MipLevels: 1,
            ArraySize: 1,
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            ..Default::default()
        };
        let data = D3D11_SUBRESOURCE_DATA {
            pSysMem: input.as_ptr().cast(),
            SysMemPitch: w * 4,
            SysMemSlicePitch: 0,
        };
        let mut source = None;
        unsafe {
            device
                .CreateTexture2D(&desc, Some(&data), Some(&mut source))
                .unwrap();
        }
        canvas.copy_input(&source.unwrap()).unwrap();
        let rgb = canvas.read().unwrap();
        assert_eq!(rgb.len(), WIDTH * HEIGHT * 3);
        for (row, bytes) in rgb.chunks_exact(WIDTH * 3).enumerate() {
            let expected = if (150..450).contains(&row) {
                [128, 0, 128]
            } else {
                [0, 0, 0]
            };
            assert!(
                bytes.chunks_exact(3).all(|px| px == expected),
                "画布第 {row} 行颜色不符"
            );
        }
    }
}
