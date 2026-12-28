//! Reads and cleans pages without translating them, for `ops/colab/ocr_worker.py`.
//!
//! `colab_ocr paddle` reads with PaddleOCR-VL, for Chinese, which the usual reader gets wrong.
//! One process reads many folders, so the models load once. Each stdin line is a
//! folder of page images; every page `N.ext` gets `N.clean.png` (text erased) and
//! `N.json` (page size and one box per text with its source) beside it. Answers on
//! stdout: `@@page N`, then `@@done` or `@@error <reason>` for the folder.

use std::{
    collections::BTreeMap,
    fs,
    io::BufRead as _,
    path::{Path, PathBuf},
    sync::Arc,
};

use anyhow::{Context as _, Result};
use koharu_config::Config;
use koharu_pipeline::{
    Committer, InpaintingModel, OcrModel, Operation, Pipeline, PipelineConfig, Request, Scope,
    Stage, StageOutput,
};
use koharu_rasterizer::{RasterOptions, Rasterizer};
use koharu_renderer::{LayerKind, Renderer};
use koharu_scene::{
    AssetInput, AssetMetadata, AssetRole, At, Authored, EntityId, LanguageTag, PageDraft, Session,
    Translation,
};
use koharu_translator::ProvidersConfig;

struct SessionCommitter<'a>(&'a mut Session);

#[async_trait::async_trait]
impl Committer for SessionCommitter<'_> {
    async fn commit(&mut self, output: StageOutput) -> Result<koharu_scene::Snapshot> {
        Ok(self.0.commit(output.patch).await?.snapshot)
    }
}

struct Worker {
    pipeline: Pipeline,
    renderer: Renderer,
    rasterizer: Rasterizer,
}

#[tokio::main]
async fn main() -> Result<()> {
    koharu_ml::init().await?;
    // The farm's models; the translation settings are never used here.
    let config = PipelineConfig {
        ocr: if std::env::args().nth(1).as_deref() == Some("paddle") {
            OcrModel::PaddleOcrVl1_6
        } else {
            OcrModel::HayaiOcr
        },
        inpainting: InpaintingModel::LaMa {},
        ..PipelineConfig::default()
    };
    let worker = Worker {
        pipeline: Pipeline::from_config(
            Config::memory(config),
            Config::memory(ProvidersConfig::default()),
            koharu_ml::device(false),
        )?,
        renderer: Renderer::new()?,
        rasterizer: Rasterizer::new()?,
    };
    println!("@@ready");
    for line in std::io::stdin().lock().lines() {
        match worker.folder(Path::new(line?.trim())).await {
            Ok(()) => println!("@@done"),
            Err(error) => println!("@@error {}", format!("{error:#}").replace('\n', " ")),
        }
    }
    Ok(())
}

impl Worker {
    async fn folder(&self, folder: &Path) -> Result<()> {
        let mut pages = fs::read_dir(folder)
            .with_context(|| format!("failed to open {}", folder.display()))?
            .map(|entry| Ok(entry?.path()))
            .collect::<Result<Vec<PathBuf>>>()?;
        pages.sort();
        for path in pages {
            let name = path
                .file_stem()
                .and_then(|stem| stem.to_str())
                .context("page file has no name")?;
            let read = self.page(&path, name).await;
            self.renderer.forget_pages();
            read.with_context(|| format!("page {name}"))?;
            println!("@@page {name}");
        }
        Ok(())
    }

    async fn page(&self, path: &Path, name: &str) -> Result<()> {
        let mut session = Session::memory().await?;
        let (page, width, height) = add_page(&mut session, path, name).await?;
        let snapshot = session.snapshot();
        self.pipeline
            .execute(
                snapshot,
                Request {
                    operation: Operation::Stages {
                        stages: vec![Stage::Detection, Stage::Ocr, Stage::Inpainting],
                    },
                    scope: Scope::Pages(vec![page]),
                    ..Request::default()
                },
                &mut SessionCommitter(&mut session),
            )
            .await?;

        let clean = self
            .renderer
            .render_without_text(&session.snapshot(), page)
            .await?;
        self.rasterizer
            .rasterize(&clean.raster_frame()?, RasterOptions::default())?
            .image
            .save(path.with_file_name(format!("{name}.clean.png")))?;

        let boxes = text_boxes(&self.renderer, &mut session, page).await?;
        fs::write(
            path.with_file_name(format!("{name}.json")),
            format!(
                r#"{{"width":{width},"height":{height},"boxes":[{}]}}"#,
                boxes.join(",")
            ),
        )?;
        Ok(())
    }
}

/// One JSON object per text that was read: where Thai would go, and the source.
async fn text_boxes(
    renderer: &Renderer,
    session: &mut Session,
    page: EntityId,
) -> Result<Vec<String>> {
    let sources = fill_with_sample_thai(session, page).await?;
    // The renderer decides where horizontal text goes inside a balloon, and it only
    // places layers that have a translation. Same reading as the farm's `farm_page_blocks`.
    let frame = renderer.render(&session.snapshot(), page).await?;
    let mut boxes = Vec::new();
    for layer in frame.layers() {
        let LayerKind::Text(text) = layer.kind() else {
            continue;
        };
        let bounds = text.layout_bounds;
        let Some(source) = sources.get(&layer.entity()) else {
            continue;
        };
        if !layer.presentation().visible || !(bounds.width > 0.0 && bounds.height > 0.0) {
            continue;
        }
        boxes.push(format!(
            r#"{{"x":{:.2},"y":{:.2},"width":{:.2},"height":{:.2},"angle":{:.2},"color":[{},{},{}],"source":{}}}"#,
            bounds.x,
            bounds.y,
            bounds.width,
            bounds.height,
            text.angle_degrees,
            text.color[0],
            text.color[1],
            text.color[2],
            json_string(source),
        ));
    }
    Ok(boxes)
}

/// Gives every text that was read a Thai text of the same length, only to have it laid
/// out; returns the source texts.
async fn fill_with_sample_thai(
    session: &mut Session,
    page: EntityId,
) -> Result<BTreeMap<EntityId, String>> {
    let snapshot = session.snapshot();
    let mut sources = BTreeMap::new();
    let Some(group) = snapshot.page(page)?.text_group()? else {
        return Ok(sources);
    };
    let mut contents = Vec::new();
    for layer in group.text_layers()? {
        let content = layer.content()?;
        let source = content.source()?.map(|source| source.text.value);
        let source = source.unwrap_or_default().trim().to_owned();
        if !source.is_empty() {
            contents.push((content.id(), source.chars().count()));
            sources.insert(layer.id(), source);
        }
    }
    let patch = snapshot.patch(|edit| {
        for (content, length) in &contents {
            edit.set(
                *content,
                &Translation {
                    text: Authored::user("กา".repeat(*length)),
                    language: Some(LanguageTag::new("th-TH")?),
                },
            )?;
        }
        Ok(())
    })?;
    session.commit(patch).await?;
    Ok(sources)
}

async fn add_page(session: &mut Session, path: &Path, name: &str) -> Result<(EntityId, u32, u32)> {
    let source = fs::read(path)?;
    let format = image::guess_format(&source).context("not an image")?;
    let decoded = image::load_from_memory(&source).context("failed to decode the image")?;
    let (width, height) = (decoded.width(), decoded.height());
    let mut page = None;
    let patch = session.snapshot().patch(|edit| {
        let id = edit.add_page(
            PageDraft::new(name, f64::from(width), f64::from(height)),
            At::End,
        )?;
        edit.set_asset(
            id,
            &AssetRole::new("source")?,
            AssetInput::new(
                Arc::<[u8]>::from(source),
                format.to_mime_type(),
                AssetMetadata {
                    width: Some(width),
                    height: Some(height),
                    attributes: BTreeMap::new(),
                },
            ),
        )?;
        page = Some(id);
        Ok(())
    })?;
    session.commit(patch).await?;
    Ok((
        page.expect("page ID is assigned by the edit"),
        width,
        height,
    ))
}

/// `koharu-pipeline` has no JSON dependency, and these boxes are the only JSON written.
fn json_string(text: &str) -> String {
    let mut escaped = String::from('"');
    for character in text.chars() {
        match character {
            '"' | '\\' => escaped.extend(['\\', character]),
            c if u32::from(c) < 0x20 => escaped.push_str(&format!("\\u{:04x}", u32::from(c))),
            c => escaped.push(c),
        }
    }
    escaped.push('"');
    escaped
}

#[cfg(test)]
mod tests {
    use super::*;
    use koharu_scene::{Geometry, Origin, SourceText, TextLayout, TextLayoutKind};

    #[test]
    fn json_string_escapes_quotes_backslashes_and_controls() {
        assert_eq!(json_string("ก\"ข\\\n"), r#""ก\"ข\\\u000a""#);
    }

    #[tokio::test]
    async fn only_text_that_was_read_becomes_a_box() {
        let mut session = Session::memory().await.unwrap();
        let mut id = None;
        let patch = session
            .snapshot()
            .patch(|edit| {
                let page = edit.add_page(PageDraft::new("1", 400.0, 600.0), At::End)?;
                for (text, x) in [("何だと", 10.0), (" ", 200.0)] {
                    let content = edit.add_text_content(page, At::End)?;
                    edit.set(
                        content,
                        &SourceText {
                            text: Authored::user(text.to_owned()),
                            language: None,
                        },
                    )?;
                    let layout = TextLayout {
                        origin: Origin::User,
                        kind: TextLayoutKind::Paragraph,
                        angle_degrees: Some(0.0),
                    };
                    let layer = edit.add_text_layer(page, At::End, content, &layout)?;
                    edit.set(layer, &Geometry::rectangle(x, 20.0, 100.0, 200.0))?;
                }
                id = Some(page);
                Ok(())
            })
            .unwrap();
        session.commit(patch).await.unwrap();

        let boxes = text_boxes(&Renderer::new().unwrap(), &mut session, id.unwrap())
            .await
            .unwrap();
        assert_eq!(boxes.len(), 1, "{boxes:?}");
        assert!(boxes[0].contains(r#""source":"何だと""#), "{boxes:?}");
    }
}
