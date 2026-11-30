use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Dock {
    #[default]
    Free, // Free（自由位置）。
    Left,
    Right,
    Top,
    Bottom,
}

impl Dock {
    fn lateral(self) -> bool {
        matches!(self, Self::Left | Self::Right)
    }
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Point {
    pub x: f64, // x（屏幕横坐标，物理像素）。
    pub y: f64, // y（屏幕纵坐标，物理像素）。
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Bounds {
    pub origin: Point, // origin（左上角）。
    pub width: f64,    // width（物理像素宽度）。
    pub height: f64,   // height（物理像素高度）。
}

impl Bounds {
    pub fn right(self) -> f64 {
        self.origin.x + self.width
    }
    pub fn bottom(self) -> f64 {
        self.origin.y + self.height
    }
    pub fn center(self) -> Point {
        Point {
            x: self.origin.x + self.width / 2.,
            y: self.origin.y + self.height / 2.,
        }
    }
    pub fn enclosing_pixels(self, margin: f64) -> Self {
        let x = self.origin.x.floor() - margin;
        let y = self.origin.y.floor() - margin;
        Self {
            origin: Point { x, y },
            width: self.right().ceil() + margin - x,
            height: self.bottom().ceil() + margin - y,
        }
    }
    pub fn interpolate(self, target: Self, progress: f64) -> Self {
        let mix = |start, end| start + (end - start) * progress;
        Self {
            origin: Point {
                x: mix(self.origin.x, target.origin.x),
                y: mix(self.origin.y, target.origin.y),
            },
            width: mix(self.width, target.width),
            height: mix(self.height, target.height),
        }
    }
}

/// 窗口局部物理坐标中的圆角矩形。悬浮球与网页最外圈同样绕中心旋转 45°。
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Contour {
    pub bounds: Bounds,
    pub radius: f64,
    pub diamond: bool,
}

impl Contour {
    pub fn interpolate(self, target: Self, progress: f64) -> Self {
        Self {
            bounds: self.bounds.interpolate(target.bounds, progress),
            radius: self.radius + (target.radius - self.radius) * progress,
            ..target
        }
    }

    pub fn outline(self) -> [(i32, i32); 36] {
        let center = self.bounds.center();
        let margin = DISPLAY_CLIP_MARGIN;
        let half_x = self.bounds.width / 2. + margin;
        let half_y = self.bounds.height / 2. + margin;
        let r = (self.radius + margin).min(half_x).min(half_y);
        std::array::from_fn(|i| {
            let corner = i / 9;
            let angle = (corner as f64 + (i % 9) as f64 / 8.) * std::f64::consts::FRAC_PI_2;
            let x = (if corner == 0 || corner == 3 {
                half_x - r
            } else {
                r - half_x
            }) + r * angle.cos();
            let y = (if corner < 2 { half_y - r } else { r - half_y }) + r * angle.sin();
            let (x, y) = if self.diamond {
                let k = std::f64::consts::FRAC_1_SQRT_2;
                ((x - y) * k, (x + y) * k)
            } else {
                (x, y)
            };
            ((center.x + x).round() as i32, (center.y + y).round() as i32)
        })
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct WorkArea {
    pub bounds: Bounds, // bounds（扣除任务栏等系统区域后的可用范围）。
    pub scale: f64,     // scale（物理像素与逻辑像素的比值）。
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Placement {
    pub anchor: Point,  // anchor（球体视觉中心，外圈完整留在工作区内）。
    pub dock: Dock,     // dock（吸附边）。
    pub area: WorkArea, // area（球体所在显示器的工作区）。
}

// 固定画布可同时容纳单行字幕、完整图文和关注时的放大区域。
pub const ORB_WIDTH: f64 = 140.;
pub const ORB_HEIGHT: f64 = 124.;
const ORB_OUTLINE_RADIUS: f64 = 54.;
const PANEL_GAP: f64 = 6.;
pub const DISPLAY_WIDTH: f64 = 256.;
pub const DISPLAY_HEIGHT: f64 = 160.;
const CAPTION_WIDTH: f64 = 126.;
const CAPTION_HEIGHT: f64 = 32.;
pub const APPROVAL_HEIGHT: f64 = 128.;
pub const NOTICE_HEIGHT: f64 = 44.;
const DISPLAY_EXPANSION: f64 = 1.25;
pub const DISPLAY_CLIP_MARGIN: f64 = 2.;
const DISPLAY_CANVAS_MARGIN: f64 = DISPLAY_CLIP_MARGIN + 1.;

#[derive(PartialEq, Serialize)]
pub struct OrbFrame {
    orb_x: f64,
    orb_y: f64,
}

#[derive(Clone, Copy, PartialEq, Serialize)]
pub struct DisplayFrame {
    x: f64,
    y: f64,
    pub scale: f64,
    width: f64,
    height: f64,
    origin_x: f64,
    origin_y: f64,
}

#[derive(Clone, Copy)]
pub struct DisplaySurface {
    pub canvas: Bounds,
    pub region: Bounds,
    pub frame: DisplayFrame,
}

pub fn snap(point: Point, area: WorkArea) -> Dock {
    let work = area.bounds;
    // 与可见球体边缘相距 16 个逻辑像素时吸附。紧贴两个边缘时水平边优先。
    let distance = 16. * area.scale;
    let half_orb = ORB_OUTLINE_RADIUS * area.scale + DISPLAY_CLIP_MARGIN + 1.;
    [
        (Dock::Left, point.x - work.origin.x),
        (Dock::Right, work.right() - point.x),
        (Dock::Top, point.y - work.origin.y),
        (Dock::Bottom, work.bottom() - point.y),
    ]
    .into_iter()
    .filter(|(_, gap)| *gap <= distance + half_orb)
    .min_by(|a, b| a.1.total_cmp(&b.1))
    .map_or(Dock::Free, |(side, _)| side)
}

pub fn pulled_inward(dock: Dock, dx: f64, dy: f64, scale: f64) -> bool {
    let distance = match dock {
        Dock::Left => dx,
        Dock::Right => -dx,
        Dock::Top => dy,
        Dock::Bottom => -dy,
        Dock::Free => 0.,
    };
    distance >= 24. * scale
}

fn fit(value: f64, origin: f64, extent: f64, size: f64) -> f64 {
    value.clamp(origin, origin + (extent - size).max(0.))
}

impl Placement {
    pub fn new(anchor: Point, dock: Dock, area: WorkArea) -> Self {
        let work = area.bounds;
        let scale = area.scale;
        // 吸附轴将球心放在工作区边线上；沿边轴和自由模式为最大外圈保留空间。
        let inset = ORB_OUTLINE_RADIUS * scale + DISPLAY_CLIP_MARGIN + 1.;
        let dx = inset.min(work.width / 2.);
        let dy = inset.min(work.height / 2.);
        let left = work.origin.x + dx;
        let top = work.origin.y + dy;
        let right = (work.right() - dx).max(left);
        let bottom = (work.bottom() - dy).max(top);
        let anchor = Point {
            x: match dock {
                Dock::Left => work.origin.x,
                Dock::Right => work.right(),
                _ => anchor.x.clamp(left, right),
            },
            y: match dock {
                Dock::Top => work.origin.y,
                Dock::Bottom => work.bottom(),
                _ => anchor.y.clamp(top, bottom),
            },
        };
        Self { anchor, dock, area }
    }

    pub fn orb_bounds(self) -> Bounds {
        let work = self.area.bounds;
        let scale = self.area.scale;
        // 原生画布保持在工作区内，球心移到画布边线时只露出朝内的一半。
        let width = (ORB_WIDTH * scale).round().min(work.width);
        let height = (ORB_HEIGHT * scale).round().min(work.height);
        Bounds {
            origin: Point {
                x: fit(
                    (self.anchor.x - width / 2.).round(),
                    work.origin.x,
                    work.width,
                    width,
                ),
                y: fit(
                    (self.anchor.y - height / 2.).round(),
                    work.origin.y,
                    work.height,
                    height,
                ),
            },
            width,
            height,
        }
    }

    pub fn orb_contour(self, active: bool) -> Contour {
        // 悬浮专用样式在半尺寸舞台绘制 141px 主体，最外圈宽度为主体的 1.26 倍。
        // 为活动态的 5% 音量脉动预留空间，避免每个音频事件都重建系统区域。
        let edge = 70.5 * 1.26 * (if active { 1.05 } else { 0.695 }) * self.area.scale;
        let window = self.orb_bounds();
        Contour {
            bounds: Bounds {
                origin: Point {
                    x: self.anchor.x - window.origin.x - edge / 2.,
                    y: self.anchor.y - window.origin.y - edge / 2.,
                },
                width: edge,
                height: edge,
            },
            radius: edge * 0.3265,
            diamond: true,
        }
    }

    pub fn orb_frame(self) -> OrbFrame {
        let window = self.orb_bounds();
        OrbFrame {
            orb_x: (self.anchor.x - window.origin.x) / self.area.scale,
            orb_y: (self.anchor.y - window.origin.y) / self.area.scale,
        }
    }

    // 按最大卡片确定锚点，字幕刷新、增减图文和关注均沿用同一侧。
    fn card_anchor(self) -> (Point, f64, f64) {
        let work = self.area.bounds;
        let scale = self.area.scale;
        let full_height = (CAPTION_HEIGHT + DISPLAY_HEIGHT) * DISPLAY_EXPANSION * scale;
        let center = self.anchor;
        let gap = (ORB_OUTLINE_RADIUS + PANEL_GAP) * scale;
        if self.dock.lateral() {
            let right = self.dock == Dock::Left;
            return (
                Point {
                    x: center.x + if right { gap } else { -gap },
                    y: center.y,
                },
                if right { 0. } else { 1. },
                0.5,
            );
        }
        if self.dock == Dock::Free {
            let vertical_space = (work.bottom() - center.y).max(center.y - work.origin.y) - gap;
            let right = work.right() - center.x;
            let left = center.x - work.origin.x;
            if vertical_space < full_height
                && right.max(left) - gap >= DISPLAY_WIDTH * DISPLAY_EXPANSION * scale
            {
                return (
                    Point {
                        x: center.x + if right >= left { gap } else { -gap },
                        y: center.y,
                    },
                    if right >= left { 0. } else { 1. },
                    0.5,
                );
            }
        }
        let below = match self.dock {
            Dock::Top => true,
            Dock::Bottom => false,
            _ => {
                work.bottom() - center.y >= gap + full_height
                    || work.bottom() - center.y >= center.y - work.origin.y
            }
        };
        (
            Point {
                x: center.x,
                y: center.y + if below { gap } else { -gap },
            },
            0.5,
            if below { 0. } else { 1. },
        )
    }

    pub fn same_arrangement(self, other: Self) -> bool {
        let (_, x, y) = self.card_anchor();
        let (_, next_x, next_y) = other.card_anchor();
        self.dock == other.dock && self.area == other.area && (x, y) == (next_x, next_y)
    }

    pub fn display_surface(
        self, caption: bool, document: bool, focused: bool, notification_height: f64,
    ) -> DisplaySurface {
        let desktop = self.area.bounds;
        // 先在工作区内给描边与像素取整留出余量，整块原生画布也不会伸出屏幕。
        let work = Bounds {
            origin: Point {
                x: desktop.origin.x + DISPLAY_CANVAS_MARGIN,
                y: desktop.origin.y + DISPLAY_CANVAS_MARGIN,
            },
            width: (desktop.width - 2. * DISPLAY_CANVAS_MARGIN).max(1.),
            height: (desktop.height - 2. * DISPLAY_CANVAS_MARGIN).max(1.),
        };
        let (anchor, align_x, align_y) = self.card_anchor();
        let full_height = CAPTION_HEIGHT + DISPLAY_HEIGHT;
        // 狭小工作区等比缩放，保留图文排版预算。
        let available_width = if align_x != 0.5 {
            if align_x == 0. {
                work.right() - anchor.x
            } else {
                anchor.x - work.origin.x
            }
        } else {
            work.width
        };
        let available_height = if align_y == 0.5 {
            work.height
        } else if align_y == 0. {
            work.bottom() - anchor.y
        } else {
            anchor.y - work.origin.y
        };
        let max_scale = (available_width / DISPLAY_WIDTH)
            .min(available_height / full_height)
            .min(self.area.scale * DISPLAY_EXPANSION)
            .max(0.01);
        let max_width = DISPLAY_WIDTH * max_scale;
        let max_height = ((full_height + APPROVAL_HEIGHT + NOTICE_HEIGHT) * max_scale)
            .min(available_height).max(1.);
        let envelope = Bounds {
            origin: Point {
                x: fit(
                    anchor.x - max_width * align_x,
                    work.origin.x,
                    work.width,
                    max_width,
                ),
                y: fit(
                    anchor.y - max_height * align_y,
                    work.origin.y,
                    work.height,
                    max_height,
                ),
            },
            width: max_width,
            height: max_height,
        };
        let canvas = envelope.enclosing_pixels(DISPLAY_CANVAS_MARGIN);
        let width = if document || notification_height > 0. {
            DISPLAY_WIDTH
        } else if caption {
            CAPTION_WIDTH
        } else {
            1.
        };
        let height = ((if document { DISPLAY_HEIGHT } else { 0. })
            + (if caption { CAPTION_HEIGHT } else { 0. }) + notification_height).max(1.);
        let max_scale = max_scale.min(max_height / height);
        let rest_scale = max_scale.min(self.area.scale);
        let scale = if document && focused {
            max_scale
        } else {
            rest_scale
        };
        // 每种可见尺寸分别贴住工作区；最大画布先触边时，小卡片仍能继续居中跟随。
        let region_at = |scale: f64| {
            let width = width * scale;
            let height = height * scale;
            Bounds {
                origin: Point {
                    x: fit(
                        anchor.x - width * align_x,
                        envelope.origin.x,
                        max_width,
                        width,
                    ) - canvas.origin.x,
                    y: fit(
                        anchor.y - height * align_y,
                        envelope.origin.y,
                        max_height,
                        height,
                    ) - canvas.origin.y,
                },
                width,
                height,
            }
        };
        let rest = region_at(rest_scale);
        let region = region_at(scale);
        // 球心在紧凑卡片近边上的投影。悬停和移开共用这个局部轴心，边界修正只改变位移。
        let origin_x = ((anchor.x - canvas.origin.x - rest.origin.x) / rest_scale).clamp(0., width);
        let origin_y =
            ((anchor.y - canvas.origin.y - rest.origin.y) / rest_scale).clamp(0., height);
        DisplaySurface {
            canvas,
            region,
            frame: DisplayFrame {
                x: region.origin.x / self.area.scale,
                y: region.origin.y / self.area.scale,
                scale: scale / self.area.scale,
                width,
                height,
                origin_x,
                origin_y,
            },
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn screen(scale: f64) -> WorkArea {
        WorkArea {
            bounds: Bounds {
                origin: Point { x: -1600., y: 40. },
                width: 1600.,
                height: 860.,
            },
            scale,
        }
    }

    fn assert_close(actual: f64, expected: f64) {
        assert!((actual - expected).abs() < 1e-8, "{actual} ≈ {expected}");
    }

    fn inside(inner: Bounds, outer: Bounds) {
        assert!(
            inner.origin.x >= outer.origin.x - 1e-8
                && inner.origin.y >= outer.origin.y - 1e-8
                && inner.right() <= outer.right() + 1e-8
                && inner.bottom() <= outer.bottom() + 1e-8,
            "{inner:?} outside {outer:?}"
        );
    }

    #[test]
    fn dock_hides_exactly_half_the_orb_and_preserves_its_whole_tangent_extent() {
        let area = screen(1.25);
        for point in [
            area.bounds.center(),
            area.bounds.origin,
            Point {
                x: area.bounds.right(),
                y: area.bounds.origin.y,
            },
            Point {
                x: area.bounds.origin.x,
                y: area.bounds.bottom(),
            },
            Point {
                x: area.bounds.right(),
                y: area.bounds.bottom(),
            },
        ] {
            for dock in [Dock::Free, Dock::Left, Dock::Right, Dock::Top, Dock::Bottom] {
                let p = Placement::new(point, dock, area);
                let window = p.orb_bounds();
                let idle = p.orb_contour(false);
                let active = p.orb_contour(true);
                assert!(idle.bounds.width < active.bounds.width);
                for shape in [idle, active] {
                    let center = shape.bounds.center();
                    assert_close(center.x + window.origin.x, p.anchor.x);
                    assert_close(center.y + window.origin.y, p.anchor.y);
                    let polygon = shape.outline();
                    inside(window, area.bounds);
                    let xs = polygon.map(|p| p.0);
                    let ys = polygon.map(|p| p.1);
                    let check_axis = |v: [i32; 36], c: f64, size: f64, near: bool, far: bool| {
                        let min = f64::from(*v.iter().min().unwrap());
                        let max = f64::from(*v.iter().max().unwrap());
                        if near || far {
                            let boundary = if near { 0. } else { size };
                            assert_close(c, boundary);
                            assert!(min < boundary && max > boundary);
                            assert!((boundary - min - (max - boundary)).abs() <= 1.);
                        } else {
                            assert!(min >= 0. && max <= size);
                        }
                    };
                    check_axis(xs, center.x, window.width, dock == Dock::Left, dock == Dock::Right);
                    check_axis(ys, center.y, window.height, dock == Dock::Top, dock == Dock::Bottom);
                    let rightmost = polygon.iter().map(|v| v.0).max().unwrap() as f64;
                    let limit = (shape.bounds.width / 2. - shape.radius) * 2f64.sqrt()
                        + shape.radius
                        + DISPLAY_CLIP_MARGIN;
                    assert!((rightmost - center.x - limit).abs() < 1.);
                    assert!(polygon.iter().all(|&(x, y)| (x as f64 - center.x).abs()
                        + (y as f64 - center.y).abs()
                        <= (shape.bounds.width / 2. + DISPLAY_CLIP_MARGIN) * 2f64.sqrt() + 1.));
                }
            }
        }
    }

    #[test]
    fn corners_dock_horizontally_and_respect_pull_distance() {
        let area = screen(1.5);
        assert_eq!(snap(area.bounds.origin, area), Dock::Left);
        for (edge, dx, dy) in [
            (Dock::Left, 1., 0.),
            (Dock::Right, -1., 0.),
            (Dock::Top, 0., 1.),
            (Dock::Bottom, 0., -1.),
        ] {
            assert!(!pulled_inward(edge, 35. * dx, 35. * dy, 1.5));
            assert!(pulled_inward(edge, 36. * dx, 36. * dy, 1.5));
        }
    }

    fn check_shapes(place: Placement) {
        let compact = place.display_surface(true, false, false, 0.);
        let body = place.display_surface(false, true, false, 0.);
        let both = place.display_surface(true, true, false, 0.);
        let hover = place.display_surface(true, true, true, 0.);
        let canvas = hover.canvas;
        let work = place.area.bounds;
        let expected = place.area.scale * both.frame.scale;
        assert_close(compact.region.width, CAPTION_WIDTH * expected);
        assert_close(
            both.region.height - body.region.height,
            CAPTION_HEIGHT * expected,
        );
        inside(compact.region, both.region);
        inside(body.region, both.region);
        inside(both.region, hover.region);
        for state in [compact, body, both, hover] {
            assert_eq!(canvas, state.canvas);
            let region = state.region;
            let screen_bounds = Bounds {
                origin: Point {
                    x: canvas.origin.x + region.origin.x,
                    y: canvas.origin.y + region.origin.y,
                },
                ..region
            };
            inside(canvas, work);
            inside(screen_bounds, work);
            inside(screen_bounds.enclosing_pixels(DISPLAY_CLIP_MARGIN), canvas);
            assert!(
                screen_bounds.right()
                    <= place.anchor.x - (ORB_OUTLINE_RADIUS + PANEL_GAP) * place.area.scale + 1e-6
                    || screen_bounds.origin.x
                        >= place.anchor.x + (ORB_OUTLINE_RADIUS + PANEL_GAP) * place.area.scale
                            - 1e-6
                    || screen_bounds.bottom()
                        <= place.anchor.y - ORB_OUTLINE_RADIUS * place.area.scale + 1e-6
                    || screen_bounds.origin.y
                        >= place.anchor.y + ORB_OUTLINE_RADIUS * place.area.scale - 1e-6
            );
        }
    }

    #[test]
    fn all_card_sizes_and_hover_hit_regions_fit_on_every_edge_and_corner() {
        for scale in [1., 1.25, 1.5, 2.] {
            let area = screen(scale);
            for dock in [Dock::Free, Dock::Left, Dock::Right, Dock::Top, Dock::Bottom] {
                for x in [
                    area.bounds.origin.x,
                    -1365.,
                    -800.4,
                    -175.,
                    area.bounds.right(),
                ] {
                    for y in [40., 112.5, 311., 470., 780., area.bounds.bottom()] {
                        let place = Placement::new(Point { x, y }, dock, area);
                        inside(place.orb_bounds(), area.bounds);
                        check_shapes(place);
                    }
                }
            }
        }
    }

    #[test]
    fn side_docks_align_every_card_with_the_orb_across_the_screen_midpoint() {
        for dock in [Dock::Left, Dock::Right] {
            let area = screen(1.25);
            for offset in [-64., -1., 0., 1., 64.] {
                let mut point = area.bounds.center();
                point.y += offset;
                let place = Placement::new(point, dock, area);
                let (anchor, ax, ay) = place.card_anchor();
                assert_close(
                    (anchor.x - place.anchor.x).abs(),
                    (ORB_OUTLINE_RADIUS + PANEL_GAP) * area.scale,
                );
                assert_close(ay, 0.5);
                for (caption, doc, focus) in [
                    (true, false, false),
                    (false, true, false),
                    (true, true, true),
                ] {
                    let s = place.display_surface(caption, doc, focus, 0.);
                    assert_close(
                        s.canvas.origin.x + s.region.origin.x + ax * s.region.width,
                        anchor.x,
                    );
                    assert_close(s.canvas.origin.y + s.region.center().y, point.y);
                    assert_close(s.frame.origin_x, ax * s.frame.width);
                    assert_close(s.frame.origin_y, s.frame.height / 2.);
                }
            }
        }
    }

    #[test]
    fn compact_and_hover_share_the_same_side_on_small_work_areas() {
        for (width, height) in [(800., 600.), (360., 300.)] {
            let area = WorkArea {
                bounds: Bounds {
                    origin: Point { x: 0., y: 0. },
                    width,
                    height,
                },
                scale: 1.5,
            };
            for dock in [Dock::Free, Dock::Top, Dock::Bottom, Dock::Left, Dock::Right] {
                check_shapes(Placement::new(Point { x: 430., y: 250. }, dock, area));
            }
        }
    }

    #[test]
    fn vertical_docking_expands_into_the_work_area_without_covering_the_orb() {
        let area = screen(1.5);
        for dock in [Dock::Top, Dock::Bottom] {
            let place = Placement::new(area.bounds.center(), dock, area);
            let compact = place.display_surface(true, false, false, 0.);
            let expanded = place.display_surface(true, true, true, 0.);
            assert_close(expanded.frame.scale, 1.25);
            assert_close(compact.region.center().x, expanded.region.center().x);
            if dock == Dock::Top {
                assert_close(compact.region.origin.y, expanded.region.origin.y);
            } else {
                assert_close(compact.region.bottom(), expanded.region.bottom());
            }
        }
    }
    #[test]
    fn upper_side_corners_keep_the_caption_inside_the_expanded_card() {
        let area = screen(1.25);
        for dock in [Dock::Left, Dock::Right] {
            let p = Placement::new(area.bounds.origin, dock, area);
            let caption = p.display_surface(true, false, false, 0.);
            let both = p.display_surface(true, true, true, 0.);
            assert_close(
                both.canvas.origin.y + both.region.origin.y,
                area.bounds.origin.y + DISPLAY_CANVAS_MARGIN,
            );
            assert_close(
                (p.anchor.y - area.bounds.origin.y).abs(),
                ORB_OUTLINE_RADIUS * area.scale + DISPLAY_CLIP_MARGIN + 1.,
            );
            assert_close(
                caption.canvas.origin.y + caption.region.center().y,
                p.anchor.y,
            );
            inside(caption.region, both.region);
            assert_close(both.region.width, 320. * area.scale);
        }
    }

    #[test]
    fn lower_side_corners_keep_the_bottom_anchor_when_text_returns() {
        let area = screen(1.25);
        for dock in [Dock::Left, Dock::Right] {
            let p = Placement::new(
                Point {
                    x: area.bounds.right(),
                    y: area.bounds.bottom(),
                },
                dock,
                area,
            );
            let caption = p.display_surface(true, false, false, 0.);
            let card = p.display_surface(true, true, true, 0.);
            assert_close(
                card.canvas.origin.y + card.region.bottom(),
                area.bounds.bottom() - DISPLAY_CANVAS_MARGIN,
            );
            assert_close(
                (p.anchor.y - area.bounds.bottom()).abs(),
                ORB_OUTLINE_RADIUS * area.scale + DISPLAY_CLIP_MARGIN + 1.,
            );
            assert_close(
                caption.canvas.origin.y + caption.region.center().y,
                p.anchor.y,
            );
            assert_close(card.region.height, 240. * area.scale);
        }
    }

    #[test]
    fn vertical_corners_center_the_display_as_far_as_the_screen_allows() {
        let area = screen(1.25);
        for dock in [Dock::Top, Dock::Bottom] {
            for x in [
                area.bounds.origin.x,
                area.bounds.right(),
                area.bounds.center().x,
            ] {
                let p = Placement::new(
                    Point {
                        x,
                        y: area.bounds.origin.y,
                    },
                    dock,
                    area,
                );
                let s = p.display_surface(true, true, true, 0.);
                let half = s.region.width / 2.;
                let center = p.anchor.x.clamp(
                    area.bounds.origin.x + half + DISPLAY_CANVAS_MARGIN,
                    area.bounds.right() - half - DISPLAY_CANVAS_MARGIN,
                );
                assert_close(s.canvas.origin.x + s.region.center().x, center);
            }
        }
    }

    #[test]
    fn side_card_clears_the_whole_orb_in_a_short_work_area() {
        let area = WorkArea {
            bounds: Bounds {
                origin: Point { x: -640., y: 0. },
                width: 640.,
                height: 270.,
            },
            scale: 1.,
        };
        for dock in [Dock::Left, Dock::Right] {
            let p = Placement::new(area.bounds.center(), dock, area);
            assert_close(
                (p.card_anchor().0.x - p.anchor.x).abs(),
                ORB_OUTLINE_RADIUS + PANEL_GAP,
            );
            check_shapes(p);
        }
    }

    #[test]
    fn card_stops_at_its_own_boundary_in_each_corner_then_resumes_following() {
        for scale in [1., 1.25, 1.5, 2.] {
            let area = screen(scale);
            let work = area.bounds;
            for dock in [Dock::Left, Dock::Right, Dock::Top, Dock::Bottom] {
                let side = dock.lateral();
                for far in [false, true] {
                    let edge = match (side, far) {
                        (true, false) => work.origin.y,
                        (true, true) => work.bottom(),
                        (false, false) => work.origin.x,
                        (false, true) => work.right(),
                    };
                    for (caption, doc, focus) in [
                        (true, false, false),
                        (false, true, false),
                        (true, true, true),
                        (false, true, true),
                        (true, true, false),
                    ] {
                        let span = if side {
                            if doc {
                                DISPLAY_HEIGHT + if caption { CAPTION_HEIGHT } else { 0. }
                            } else {
                                CAPTION_HEIGHT
                            }
                        } else if doc {
                            DISPLAY_WIDTH
                        } else {
                            CAPTION_WIDTH
                        };
                        let half = span * scale * if focus { DISPLAY_EXPANSION } else { 1. } / 2.;
                        for distance in [
                            half + 16. * scale,
                            half,
                            half / 2.,
                            0.,
                            half / 2.,
                            half + 4. * scale,
                        ] {
                            let coord = edge + if far { -distance } else { distance };
                            let mut p = work.center();
                            if side {
                                p.y = coord;
                            } else {
                                p.x = coord;
                            }
                            let place = Placement::new(p, dock, area);
                            let ball_distance =
                                distance.max(ORB_OUTLINE_RADIUS * scale + DISPLAY_CLIP_MARGIN + 1.);
                            let ball_center =
                                edge + if far { -ball_distance } else { ball_distance };
                            assert_close(
                                if side { place.anchor.y } else { place.anchor.x },
                                ball_center,
                            );
                            let s = place.display_surface(caption, doc, focus, 0.);
                            let actual = if side {
                                s.canvas.origin.y + s.region.center().y
                            } else {
                                s.canvas.origin.x + s.region.center().x
                            };
                            assert_close(
                                actual,
                                edge + if far {
                                    -ball_distance.max(half + DISPLAY_CANVAS_MARGIN)
                                } else {
                                    ball_distance.max(half + DISPLAY_CANVAS_MARGIN)
                                },
                            );
                            let rest = place.display_surface(caption, doc, false, 0.);
                            let pivot = if side {
                                rest.canvas.origin.y
                                    + rest.region.origin.y
                                    + s.frame.origin_y * rest.frame.scale * scale
                            } else {
                                rest.canvas.origin.x
                                    + rest.region.origin.x
                                    + s.frame.origin_x * rest.frame.scale * scale
                            };
                            assert_close(pivot, ball_center);
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn both_hover_states_fit_in_one_canvas_and_keep_the_old_hit_area() {
        let area = screen(1.5);
        for dock in [Dock::Free, Dock::Left, Dock::Right, Dock::Top, Dock::Bottom] {
            let p = Placement::new(area.bounds.center(), dock, area);
            for caption in [false, true] {
                let plain = p.display_surface(caption, true, false, 0.);
                let hover = p.display_surface(caption, true, true, 0.);
                assert_eq!(plain.canvas, hover.canvas);
                inside(plain.region, hover.region);
                assert_close(hover.frame.scale, 1.25);
                assert_close(
                    plain.region.height,
                    (if caption { 192. } else { 160. }) * area.scale,
                );
            }
        }
    }

    #[test]
    fn notifications_use_the_same_canvas_and_fit_across_docks() {
        let area = screen(1.5);
        for dock in [Dock::Free, Dock::Left, Dock::Right, Dock::Top, Dock::Bottom] {
            let p = Placement::new(area.bounds.center(), dock, area);
            let empty = p.display_surface(false, false, false, 0.);
            let message = p.display_surface(false, false, false, NOTICE_HEIGHT);
            let approval = p.display_surface(false, false, false, APPROVAL_HEIGHT);
            let both = p.display_surface(true, true, true, APPROVAL_HEIGHT + NOTICE_HEIGHT);
            assert_eq!(empty.canvas, both.canvas);
            assert_eq!(message.canvas, both.canvas);
            assert_eq!(approval.canvas, both.canvas);
            assert_close(empty.frame.height, 1.);
            assert_close(message.frame.height, NOTICE_HEIGHT);
            assert_close(approval.frame.height, APPROVAL_HEIGHT);
            assert_close(both.frame.height, DISPLAY_HEIGHT + CAPTION_HEIGHT + APPROVAL_HEIGHT + NOTICE_HEIGHT);
            for surface in [empty, message, approval, both] {
                inside(surface.region, Bounds { origin: Point { x: 0., y: 0. }, ..surface.canvas });
            }
        }
    }

    #[test]
    fn fractional_scale_leaves_room_for_antialiased_edges_on_all_card_sizes() {
        for scale in [1., 1.25, 1.5] {
            let p = Placement::new(
                Point {
                    x: -417.4,
                    y: 381.6,
                },
                Dock::Right,
                screen(scale),
            );
            for (caption, doc, focus) in [
                (true, false, false),
                (false, true, false),
                (true, true, true),
            ] {
                let s = p.display_surface(caption, doc, focus, 0.);
                let clip = s.region.enclosing_pixels(DISPLAY_CLIP_MARGIN);
                assert!(s.region.origin.x - clip.origin.x >= DISPLAY_CLIP_MARGIN);
                assert!(s.region.origin.y - clip.origin.y >= DISPLAY_CLIP_MARGIN);
                assert!(clip.right() - s.region.right() >= DISPLAY_CLIP_MARGIN);
                assert!(clip.bottom() - s.region.bottom() >= DISPLAY_CLIP_MARGIN);
                assert!(clip.origin.x >= 0. && clip.origin.y >= 0.);
                assert!(clip.right() <= s.canvas.width && clip.bottom() <= s.canvas.height);
            }
        }
    }
}
