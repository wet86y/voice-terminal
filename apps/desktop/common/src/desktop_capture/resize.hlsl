// 按输入像素与目标像素覆盖面积加权。输出纹理自带黑边，颜色打包为低三字节红、绿、蓝。
Texture2D<float4> source : register(t0);
RWTexture2D<uint> canvas : register(u0);

[numthreads(8, 8, 1)]
void resize(uint3 id : SV_DispatchThreadID) {
    uint sw, sh, cw, ch;
    source.GetDimensions(sw, sh);
    canvas.GetDimensions(cw, ch);
    if (id.x >= cw || id.y >= ch) return;
    uint2 fit = max(uint2(1, 1), (uint2)round(float2(sw, sh) * min((float)cw / sw, (float)ch / sh)));
    int2 p = (int2)id.xy - (int2)((uint2(cw, ch) - fit) / 2);
    uint packed = 0;
    if (all(p >= 0) && all(p < (int2)fit)) {
        float2 ratio = float2(sw, sh) / fit;
        float2 lo = p * ratio, hi = min(float2(sw, sh), (p + 1) * ratio);
        float3 sum = 0;
        for (int y = (int)lo.y; y < (int)ceil(hi.y); ++y) {
            float weight = min(hi.y, y + 1) - max(lo.y, y);
            for (int x = (int)lo.x; x < (int)ceil(hi.x); ++x) {
                sum += source.Load(int3(x, y, 0)).rgb * weight * (min(hi.x, x + 1) - max(lo.x, x));
            }
        }
        uint3 rgb = (uint3)round(saturate(sum / ((hi.x-lo.x)*(hi.y-lo.y))) * 255);
        packed = rgb.r | (rgb.g << 8) | (rgb.b << 16);
    }
    canvas[id.xy] = packed;
}
