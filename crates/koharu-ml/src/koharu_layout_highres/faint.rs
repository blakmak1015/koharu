//! Large lettering the network is unsure of. It learned from manga, and
//! manhwa narration set in huge type outside any balloon scores 0.1 to 0.26
//! as text where a balloon's scores 0.9. A drawn sound effect that large is
//! told apart by its own class.

use super::Detection;

/// The lowest confidence large text keeps.
pub(super) const THRESHOLD: f32 = 0.1;

/// Large text's shorter side, at least, of the page's width.
const SIDE: f32 = 0.08;

/// The most of the smaller box that text may share with other lettering to be
/// lettering of its own.
const OVERLAP: f32 = 0.1;

/// Drops the text scoring no more than `threshold`, but large text that lies
/// off the page's other lettering.
pub(super) fn keep_large(detections: &mut Vec<Detection>, threshold: f32, width: u32) {
    let (mut faint, mut kept): (Vec<_>, Vec<_>) = detections
        .drain(..)
        .partition(|detection| detection.label == "text" && detection.score <= threshold);
    faint.sort_by(|left, right| right.score.total_cmp(&left.score));
    for text in faint {
        let [left, top, right, bottom] = text.bbox;
        if (right - left).min(bottom - top) >= width as f32 * SIDE
            && !kept.iter().any(|other| {
                matches!(other.label.as_str(), "text" | "onomatopoeia")
                    && shared(text.bbox, other.bbox) > OVERLAP
            })
        {
            kept.push(text);
        }
    }
    *detections = kept;
}

/// The area two boxes share, of the smaller one's.
fn shared(a: [f32; 4], b: [f32; 4]) -> f32 {
    let width = (a[2].min(b[2]) - a[0].max(b[0])).max(0.0);
    let height = (a[3].min(b[3]) - a[1].max(b[1])).max(0.0);
    let area = |bbox: [f32; 4]| (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]);
    width * height / area(a).min(area(b)).max(1.0)
}

#[cfg(test)]
mod tests {
    use super::super::Mask;
    use super::*;

    #[test]
    fn large_faint_text_is_kept_unless_it_is_a_sound_effect() {
        let detection = |label: &str, score: f32, bbox: [f32; 4]| Detection {
            label: label.to_owned(),
            score,
            bbox,
            mask: Mask {
                x: 0,
                y: 0,
                width: 0,
                height: 0,
                pixels: Vec::new(),
            },
        };
        let mut detections = vec![
            detection("text", 0.9, [100.0, 50.0, 500.0, 200.0]),
            // Part of the one above.
            detection("text", 0.2, [100.0, 50.0, 300.0, 200.0]),
            // Narration, and one line of it.
            detection("text", 0.24, [74.0, 745.0, 609.0, 1085.0]),
            detection("text", 0.14, [137.0, 746.0, 553.0, 885.0]),
            // Small.
            detection("text", 0.15, [20.0, 1200.0, 200.0, 1230.0]),
            // A sound effect, and the same as text.
            detection("onomatopoeia", 0.6, [100.0, 1400.0, 400.0, 1700.0]),
            detection("text", 0.2, [100.0, 1400.0, 400.0, 1700.0]),
        ];

        keep_large(&mut detections, 0.25, 690);

        let kept: Vec<f32> = detections.iter().map(|kept| kept.score).collect();
        assert_eq!(kept, [0.9, 0.6, 0.24]);
    }
}
