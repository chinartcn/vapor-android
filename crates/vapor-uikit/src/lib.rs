//! UI 宿主底座（换栈文档 1）。
//!
//! * `rust_widgets`：控件、事件、主题、动画与渲染后端（wgpu / 软件 / SVG）。
//!   mobile profile 已在依赖中固定为 `=4.4.1`，其内部布局不可替换。
//! * `taffy`：应用级布局计算器。用 Flex/Grid 算出坐标，再通过 rust_widgets
//!   的几何设置接口喂给控件；两者职责不同，不是替换关系。
//!
//! 本 crate 只提供底座与冒烟验证，不含任何 Vapor 应用控件，也不接管现有
//! Python UI 路径——PoC（Android 真机 5 项）全部通过前不迁移应用。

pub use rust_widgets;
pub use taffy;

/// 锁定的 rust_widgets 版本（与 Cargo.toml 的 `=4.4.1` 一致）。
pub const RUST_WIDGETS_PIN: &str = "4.4.1";

/// Taffy 版本。
pub const TAFFY_PIN: &str = "0.15.1";

#[cfg(test)]
mod tests {
    use super::taffy::prelude::*;

    #[test]
    fn taffy_flex_row_computes_expected_geometry() {
        let mut tree: TaffyTree<()> = TaffyTree::new();
        let child = tree
            .new_leaf(Style {
                size: Size {
                    width: length(50.0),
                    height: length(20.0),
                },
                ..Default::default()
            })
            .unwrap();
        let root = tree
            .new_with_children(
                Style {
                    size: Size {
                        width: length(100.0),
                        height: length(20.0),
                    },
                    flex_direction: FlexDirection::Row,
                    ..Default::default()
                },
                &[child],
            )
            .unwrap();
        tree.compute_layout(
            root,
            Size {
                width: length(100.0),
                height: length(20.0),
            },
        )
        .unwrap();
        let layout = tree.layout(child).unwrap();
        assert_eq!(layout.size.width, 50.0);
        assert_eq!(layout.size.height, 20.0);
        assert_eq!(layout.location.x, 0.0);
    }
}
