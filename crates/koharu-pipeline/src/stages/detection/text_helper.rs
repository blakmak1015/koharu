//! A program that finds the text of a page in place of koharu's detector, which then only
//! gives the balloons and panels: `ops/colab/layout3.py`, whose head describes the answers.

use std::{
    io::{BufRead as _, BufReader, Write as _},
    path::PathBuf,
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
};

use anyhow::{Context as _, Result, bail, ensure};
use image::{
    DynamicImage, ExtendedColorType, ImageEncoder as _,
    codecs::png::{CompressionType, FilterType, PngEncoder},
};
use koharu_ml::koharu_layout_rfdetr_seg_2xl::{KoharuLayoutDetection, KoharuLayoutMask};

const COMMAND: &str = "KOHARU_TEXT_HELPER";

pub(crate) fn is_set() -> bool {
    std::env::var_os(COMMAND).is_some()
}

pub(super) struct TextHelper {
    child: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
    page: PathBuf,
}

impl TextHelper {
    /// Starts the program `KOHARU_TEXT_HELPER` names, its words split at spaces.
    pub(super) fn from_env() -> Result<Option<Self>> {
        let Ok(command) = std::env::var(COMMAND) else {
            return Ok(None);
        };
        let mut words = command.split_whitespace();
        let mut child = Command::new(words.next().context("KOHARU_TEXT_HELPER is empty")?)
            .args(words)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .with_context(|| format!("failed to start {command}"))?;
        Ok(Some(Self {
            input: child.stdin.take().context("no input to the text helper")?,
            output: BufReader::new(child.stdout.take().context("no text helper output")?),
            page: std::env::temp_dir().join(format!("koharu-text-{}.png", child.id())),
            child,
        }))
    }

    pub(super) fn read(&mut self, image: &DynamicImage) -> Result<Vec<KoharuLayoutDetection>> {
        let image = image.to_rgb8();
        let file = std::fs::File::create(&self.page)?;
        PngEncoder::new_with_quality(file, CompressionType::Fast, FilterType::NoFilter)
            .write_image(
                image.as_raw(),
                image.width(),
                image.height(),
                ExtendedColorType::Rgb8,
            )?;
        writeln!(self.input, "{}", self.page.display())?;
        self.input.flush()?;
        let head = self.line()?;
        let Some(count) = head.strip_prefix("ok ") else {
            bail!("text helper: {head}");
        };
        let lines = (0..count.parse()?)
            .map(|_| self.line())
            .collect::<Result<Vec<String>>>()?;
        let masks = std::fs::read(self.page.with_extension("png.masks"))?;
        texts(&lines, &masks, image.dimensions())
    }

    fn line(&mut self) -> Result<String> {
        let mut line = String::new();
        ensure!(
            self.output.read_line(&mut line)? > 0,
            "the text helper stopped"
        );
        Ok(line.trim_end().to_owned())
    }
}

impl Drop for TextHelper {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_file(&self.page);
        let _ = std::fs::remove_file(self.page.with_extension("png.masks"));
    }
}

fn texts(
    lines: &[String],
    mut masks: &[u8],
    (page_width, page_height): (u32, u32),
) -> Result<Vec<KoharuLayoutDetection>> {
    lines
        .iter()
        .map(|line| {
            let numbers = line
                .split(' ')
                .map(str::parse)
                .collect::<Result<Vec<f32>, _>>()
                .with_context(|| format!("text helper answered {line}"))?;
            let &[score, left, top, right, bottom, x, y, width, height] = numbers.as_slice() else {
                bail!("text helper answered {line}");
            };
            let [x, y, width, height] = [x, y, width, height].map(|value| value as u32);
            ensure!(
                x + width <= page_width && y + height <= page_height,
                "text helper answered a mask outside the page: {line}"
            );
            let (pixels, rest) = masks
                .split_at_checked(width as usize * height as usize)
                .context("text helper masks are cut short")?;
            masks = rest;
            Ok(KoharuLayoutDetection {
                label_id: 0,
                label: "text".to_owned(),
                score,
                bbox: [left, top, right, bottom],
                area: pixels.iter().filter(|value| **value != 0).count() as u32,
                mask: KoharuLayoutMask {
                    x,
                    y,
                    width,
                    height,
                    pixels: pixels.to_vec(),
                },
            })
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn each_text_gets_its_own_mask() {
        let lines = [
            "0.9 1 2 3 4 1 2 2 1".to_owned(),
            "0.5 5 5 6 7 5 5 1 2".to_owned(),
        ];
        let found = texts(&lines, &[255, 0, 0, 255], (10, 10)).unwrap();
        assert_eq!(found[0].bbox, [1.0, 2.0, 3.0, 4.0]);
        assert!(found[0].mask.contains(1, 2) && !found[0].mask.contains(2, 2));
        assert!(found[1].mask.contains(5, 6) && !found[1].mask.contains(5, 5));
        assert!(texts(&lines, &[255, 0, 0], (10, 10)).is_err());
        assert!(texts(&lines, &[255, 0, 0, 255], (10, 6)).is_err());
    }
}
