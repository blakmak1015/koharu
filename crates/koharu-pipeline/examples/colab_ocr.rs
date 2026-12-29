//! Reads and cleans pages without translating them, for the Colab worker of
//! manga-th.net, whose site writes the Thai later.
//!
//! `colab_ocr [paddle] [flux]`: `paddle` reads with PaddleOCR-VL, for Chinese,
//! and `flux` redraws what lies under lettering over art with FLUX.3 Klein
//! instead of LaMa.
//!
//! One process works through many folders, so the models load once. Each stdin
//! line is a folder of page images; every page `N.ext` gets `N.clean.png`, its
//! text erased, and `N.json`, its size and a box for each text with its source,
//! beside it. It answers on stdout: `@@page N` for each page, then `@@done` or
//! `@@error <reason>` for the folder.

use std::{
    io::BufRead as _,
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};

use anyhow::{Context as _, Result, bail};
use icu_locale_core::{LanguageIdentifier, langid};
use image::RgbImage;
use koharu_pipeline::{
    Event, Inpainter, Outcome, Pipeline, PipelineConfig, Recognizer, Request, Stage, Target, place,
};
use koharu_renderer::RendererConfig;
use koharu_scene::{Edit, Frame, Hash, LayerId, Meta, Op, PageId, Session, Tile};
use kurbo::{BezPath, Point, Rect, Shape as _};
use parking_lot::Mutex;
use serde_json::{Value, json};
use tracing_subscriber::EnvFilter;

const THAI: LanguageIdentifier = langid!("th");

/// Longer than any folder takes.
const DAY: Duration = Duration::from_secs(24 * 60 * 60);

#[tokio::main]
async fn main() -> Result<()> {
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("warn"));
    tracing_subscriber::fmt()
        .with_env_filter(filter)
        .with_writer(std::io::stderr)
        .init();
    let mut config = PipelineConfig::default();
    for option in std::env::args().skip(1) {
        match option.as_str() {
            "paddle" => config.recognizer.model = Recognizer::PaddleOcrVl,
            "flux" => config.inpainter.model = Inpainter::Flux3Klein,
            _ => bail!("unknown option {option}"),
        }
    }
    let pipeline = Pipeline::new(config);
    println!("@@ready");
    for line in std::io::stdin().lock().lines() {
        match folder(&pipeline, Path::new(line?.trim())).await {
            Ok(()) => println!("@@done"),
            Err(error) => println!("@@error {}", format!("{error:#}").replace('\n', " ")),
        }
    }
    Ok(())
}

/// Reads and cleans the folder's pages in a project of their own, which goes
/// with everything kept of them once they're saved.
async fn folder(pipeline: &Pipeline, folder: &Path) -> Result<()> {
    let mut files = fs_err::read_dir(folder)?
        .map(|entry| Ok(entry?.path()))
        .collect::<Result<Vec<PathBuf>>>()?;
    files.sort();
    let project = tempfile::tempdir()?;
    let session = import(&project.path().join("pages.khr"), &files)?;
    let id = session.project().id();
    let session = Arc::new(Mutex::new(session));
    let run = pipeline.run(
        Arc::clone(&session),
        Request {
            target: Target::Project,
            stages: [Stage::Detect, Stage::Recognize, Stage::Inpaint].into(),
            config: None,
        },
    )?;
    let told = pipeline.history(run, DAY).await?;
    pipeline.close(id);
    match told.last() {
        Some(Event::Ended {
            outcome: Outcome::Failed { reason, .. },
            ..
        }) => bail!("{reason}"),
        Some(Event::Ended { .. }) => {}
        _ => bail!("the run didn't end"),
    }
    tokio::task::spawn_blocking(move || {
        let mut session = session.lock();
        let pages: Vec<PageId> = session.project().pages().map(|page| page.id).collect();
        for (page, file) in pages.into_iter().zip(files) {
            let name = file
                .file_stem()
                .and_then(|stem| stem.to_str())
                .context("a page's file has no name")?;
            save(&mut session, page, &file, name).with_context(|| format!("page {name}"))?;
            println!("@@page {name}");
        }
        Ok(())
    })
    .await?
}

/// A new project at `path` with a page for each of `files`.
fn import(path: &Path, files: &[PathBuf]) -> Result<Session> {
    let mut meta = Meta::default();
    for (kernel, faces) in RendererConfig::default().styles {
        meta.styles.insert(kernel, faces.into_iter().collect());
    }
    let mut session = Session::create(path, meta)?;
    let mut ops = Vec::new();
    for (index, file) in files.iter().enumerate() {
        let bytes = fs_err::read(file)?;
        let background = Some(Hash::of(&bytes));
        ops.push(Op::AddFile { bytes });
        ops.push(Op::AddPage {
            id: None,
            index,
            size: None,
            background,
            region: None,
            name: None,
        });
    }
    session.apply(Edit {
        label: "Import".to_owned(),
        ops,
    })?;
    Ok(session)
}

/// Writes `page`'s cleaned scan and its boxes beside `file`.
fn save(session: &mut Session, page: PageId, file: &Path, name: &str) -> Result<()> {
    let clean = cleaned(session, page)?;
    clean.save(file.with_file_name(format!("{name}.clean.png")))?;
    let page = json!({
        "width": clean.width(),
        "height": clean.height(),
        "boxes": boxes(session, page)?,
    });
    fs_err::write(
        file.with_file_name(format!("{name}.json")),
        page.to_string(),
    )?;
    Ok(())
}

/// `page`'s scan with its blocks' clean-ups over it, each through its mask.
fn cleaned(session: &Session, page: PageId) -> Result<RgbImage> {
    let project = session.project();
    let background = project
        .page(page)?
        .background
        .context("the page has no scan")?;
    let mut clean = image::load_from_memory(&session.file(&background.file)?)?.to_rgb8();
    let size = i64::from(Tile::SIZE);
    for (_, block) in project.blocks(page)? {
        let mask = session.tiles(block.mask.id, None)?;
        let Some((rect, mask)) = mask.coverage(clean.width(), clean.height()) else {
            continue;
        };
        let tiles = session.tiles(block.cleanup.id, None)?;
        for tile in &tiles.tiles {
            let left = i64::from(tile.x) * size + i64::from(tiles.offset.x);
            let top = i64::from(tile.y) * size + i64::from(tiles.offset.y);
            for (at, &[r, g, b, a]) in tile.pixels.as_chunks::<4>().0.iter().enumerate() {
                let (x, y) = (left + at as i64 % size, top + at as i64 / size);
                let inside = u32::try_from(x - i64::from(rect.x))
                    .ok()
                    .zip(u32::try_from(y - i64::from(rect.y)).ok())
                    .and_then(|(x, y)| mask.get_pixel_checked(x, y))
                    .is_some_and(|covered| covered.0[0] != 0);
                if a != 0 && inside {
                    clean.put_pixel(x as u32, y as u32, image::Rgb([r, g, b]));
                }
            }
        }
    }
    Ok(clean)
}

/// Each text that was read, and where Thai would go: a Thai text of about its
/// length is placed as a translation is, only to learn its room.
fn boxes(session: &mut Session, page: PageId) -> Result<Vec<Value>> {
    let sources: Vec<(LayerId, String)> = session
        .project()
        .blocks(page)?
        .into_iter()
        .map(|(id, block)| (id, block.source.content.text().trim().to_owned()))
        .filter(|(_, source)| !source.is_empty())
        .collect();
    if sources.is_empty() {
        return Ok(Vec::new());
    }
    // Spaces, as Thai breaks its lines between words and this is none.
    let samples: Vec<(LayerId, String)> = sources
        .iter()
        .map(|(id, source)| (*id, vec!["กา"; source.chars().count()].join(" ")))
        .collect();
    let mut ops: Vec<Op> = samples
        .iter()
        .map(|(id, text)| Op::SetText {
            layer: (*id).into(),
            text: text.clone(),
        })
        .collect();
    for (id, patch) in place(&session.project(), page, &samples, &THAI)? {
        ops.push(Op::UpdateLayer {
            layer: id.into(),
            patch,
        });
    }
    session.apply(Edit {
        label: "Sample".to_owned(),
        ops,
    })?;
    let project = session.project();
    let placed = project.blocks(page)?;
    let mut boxes = Vec::new();
    for (id, source) in sources {
        let (text, source_frame) = placed
            .iter()
            .find(|(placed, _)| *placed == id)
            .and_then(|(_, block)| Some((block.translation.as_ref()?, &block.source.frame)))
            .context("a sample wasn't placed")?;
        // Both frames lie in the source's own coordinates, before its tilt.
        let (Some(room), Some(original)) = (extent(&text.frame), extent(source_frame)) else {
            continue;
        };
        let room = match &text.frame {
            Frame::Path { path, .. } => inscribed(&BezPath::from(path), original),
            _ => room,
        };
        let Some((bounds, angle)) = upright(room, |point| text.transform.map(point)) else {
            continue;
        };
        let fill = text.style.chars.fill.map_or([0.0; 4], |fill| fill.0);
        let [r, g, b, _] = fill.map(|value| (value.clamp(0.0, 1.0) * 255.0).round() as u8);
        boxes.push(json!({
            "x": bounds.x0,
            "y": bounds.y0,
            "width": bounds.width(),
            "height": bounds.height(),
            "angle": angle,
            "color": [r, g, b],
            "source": source,
        }));
    }
    Ok(boxes)
}

/// The box around `frame`, in its text's own coordinates.
fn extent(frame: &Frame) -> Option<Rect> {
    match frame {
        Frame::Point => None,
        Frame::Box { bounds, .. } => Some(Rect::from(*bounds)),
        Frame::Path { path, .. } => Some(BezPath::from(path).bounding_box()),
    }
}

/// The largest box inside `outline` about its middle or about `source`'s,
/// where the letters stood; `source` itself when neither lies inside. The site
/// letters a box, and one around a round balloon would letter past its paper.
fn inscribed(outline: &BezPath, source: Rect) -> Rect {
    const STEPS: u32 = 20;
    let bounds = outline.bounding_box();
    let inside = |rect: &Rect| {
        (0..=STEPS).all(|step| {
            let along = f64::from(step) / f64::from(STEPS);
            let x = rect.x0 + rect.width() * along;
            let y = rect.y0 + rect.height() * along;
            [(x, rect.y0), (x, rect.y1), (rect.x0, y), (rect.x1, y)]
                .into_iter()
                .all(|point| outline.winding(point.into()) != 0)
        })
    };
    let share = |step: u32| f64::from(step) / f64::from(STEPS);
    [bounds.center(), source.center()]
        .into_iter()
        .flat_map(|middle| {
            (1..STEPS).flat_map(move |across| {
                (1..STEPS).map(move |down| {
                    let size = (
                        bounds.width() * share(across),
                        bounds.height() * share(down),
                    );
                    Rect::from_center_size(middle, size)
                })
            })
        })
        .filter(inside)
        .max_by(|a, b| a.area().total_cmp(&b.area()))
        .unwrap_or(source)
}

/// `rect` as `map` puts it on the page: the box to turn about its centre, and
/// by how many degrees.
fn upright(rect: Rect, map: impl Fn(Point) -> Option<Point>) -> Option<(Rect, f64)> {
    let middle = map(rect.center())?;
    let corner = map(rect.origin())?;
    let across = map(Point::new(rect.x1, rect.y0))? - corner;
    let down = map(Point::new(rect.x0, rect.y1))? - corner;
    let bounds = Rect::from_center_size(middle, (across.hypot(), down.hypot()));
    Some((bounds, across.atan2().to_degrees()))
}

#[cfg(test)]
mod tests {
    use kurbo::{Affine, Ellipse, Vec2};

    use super::*;

    #[test]
    fn a_turned_box_keeps_its_size_and_centre() {
        let rect = Rect::new(10.0, 20.0, 110.0, 60.0);
        let turn = Affine::rotate_about(30_f64.to_radians(), rect.center());
        let moved = Affine::translate(Vec2::new(5.0, 0.0)) * turn;

        let (bounds, angle) = upright(rect, |point| Some(moved * point)).unwrap();

        assert!((angle - 30.0).abs() < 1e-6);
        assert!((bounds.x0 - 15.0).abs() < 1e-6 && (bounds.y1 - 60.0).abs() < 1e-6);
    }

    #[test]
    fn a_round_balloons_box_keeps_its_corners_inside() {
        let balloon = Ellipse::new((200.0, 100.0), (100.0, 50.0), 0.0).to_path(0.1);

        let rect = inscribed(&balloon, Rect::new(190.0, 90.0, 210.0, 110.0));

        assert_eq!(rect.center(), Point::new(200.0, 100.0));
        assert!((rect.width() / 200.0 - 0.7).abs() < 0.06, "{rect:?}");
        assert!((rect.height() / 100.0 - 0.7).abs() < 0.06, "{rect:?}");
    }
}
