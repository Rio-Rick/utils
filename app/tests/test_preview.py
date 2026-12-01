from __future__ import annotations

from PIL import Image
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QSlider

from app.engines.image_engine import Preview
from app.ui.components.preview import CompareView, PreviewPanel


def test_before_after_divider_and_slider_stay_in_sync(qapp: QApplication) -> None:
    preview = Preview(
        before=Image.new("RGB", (120, 80), "red"),
        after=Image.new("RGB", (120, 80), "blue"),
        before_size=1200,
        after_size=600,
        fmt="WEBP",
        dimensions=(120, 80),
        notes=(),
    )
    panel = PreviewPanel()
    panel.resize(640, 480)
    panel.show_preview(preview)
    panel.show()
    qapp.processEvents()

    compare = panel.findChild(CompareView, "before_after_view")
    slider = panel.findChild(QSlider, "before_after_slider")
    assert compare is not None and slider is not None
    assert compare.width() > 0

    slider.setValue(20)
    assert compare._split == 20

    image_rect = compare._image_rect()
    start_x = round(image_rect.left() + image_rect.width() * 0.25)
    end_x = round(image_rect.left() + image_rect.width() * 0.75)
    y = round(image_rect.center().y())
    QTest.mousePress(compare, Qt.MouseButton.LeftButton, pos=QPoint(start_x, y))
    QTest.mouseMove(compare, QPoint(end_x, y))
    QTest.mouseRelease(compare, Qt.MouseButton.LeftButton, pos=QPoint(end_x, y))
    assert slider.value() == 75

    slider.setValue(0)
    qapp.processEvents()
    before_pixel = compare.grab().toImage().pixelColor(compare.width() // 2, y)
    slider.setValue(100)
    qapp.processEvents()
    after_pixel = compare.grab().toImage().pixelColor(compare.width() // 2, y)
    assert before_pixel.red() > 200 and before_pixel.blue() < 50
    assert after_pixel.blue() > 200 and after_pixel.red() < 50

    panel.close()


def test_before_after_size_labels_get_readable_width(qapp: QApplication) -> None:
    panel = PreviewPanel()
    panel.resize(640, 480)
    panel.show()
    panel.show_preview(Preview(
        before=Image.new("RGB", (512, 512), "red"),
        after=Image.new("RGB", (512, 512), "blue"),
        before_size=287600,
        after_size=7000,
        fmt="WEBP",
        dimensions=(512, 512),
        notes=(),
    ))
    qapp.processEvents()

    labels = {
        label.text().split(":", 1)[0]: label
        for label in panel.findChildren(QLabel)
        if label.text().startswith(("Before:", "After:"))
    }
    assert labels.keys() == {"Before", "After"}
    assert all(label.width() >= panel._body.width() * 0.4 for label in labels.values())
    panel.close()
