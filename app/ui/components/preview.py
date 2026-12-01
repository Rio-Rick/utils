"""Before/after and video-frame previews."""

from __future__ import annotations

from typing import Any

from PIL import Image
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from app.core.formatting import human_size, reduction_text, timecode
from app.ui.components.common import card, text_label
from app.ui.i18n import tr


def _qt_image(image: Image.Image) -> QImage:
    converted = image.convert("RGBA")
    data = converted.tobytes("raw", "RGBA")
    return QImage(data, converted.width, converted.height, converted.width * 4, QImage.Format.Format_RGBA8888).copy()


class CompareView(QWidget):
    """A draggable split view of the original and the converted image."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._before = QPixmap()
        self._after = QPixmap()
        self._split = 50
        self.setMinimumHeight(230)
        self.setMouseTracking(True)

    def set_images(self, before: Image.Image, after: Image.Image) -> None:
        """Set the preview images."""
        self._before, self._after = QPixmap.fromImage(_qt_image(before)), QPixmap.fromImage(_qt_image(after))
        self.update()

    def set_split(self, percent: int) -> None:
        """Set the exposed after-image area (0..100)."""
        self._split = max(0, min(100, percent))
        self.update()

    def paintEvent(self, event) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        rect = self.rect().adjusted(2, 2, -2, -2)
        painter.fillRect(rect, QColor("#101319"))
        image_rect = QRectF(rect).adjusted(8, 8, -8, -28)
        if self._before.isNull() or self._after.isNull():
            painter.setPen(QColor("#9099a8"))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, tr("Preview unavailable"))
            painter.end()
            return
        source = self._before.size()
        target = self._after.size()
        width, height = max(source.width(), target.width()), max(source.height(), target.height())
        scale = min(image_rect.width() / max(1, width), image_rect.height() / max(1, height))
        draw_w, draw_h = source.width() * scale, source.height() * scale
        draw_rect = QRectF(
            image_rect.center().x() - draw_w / 2,
            image_rect.center().y() - draw_h / 2,
            draw_w,
            draw_h,
        )
        painter.drawPixmap(draw_rect, self._before, QRectF(self._before.rect()))
        split_x = image_rect.left() + image_rect.width() * self._split / 100
        painter.save()
        painter.setClipRect(QRectF(image_rect.left(), image_rect.top(), max(0, split_x - image_rect.left()), image_rect.height()))
        painter.drawPixmap(draw_rect, self._after, QRectF(self._after.rect()))
        painter.restore()
        painter.setPen(QPen(QColor("#ffffff"), 2))
        painter.drawLine(split_x, image_rect.top(), split_x, image_rect.bottom())
        painter.setPen(QColor("#ffffff"))
        painter.setBrush(QColor("#1c212a"))
        painter.drawEllipse(QRectF(split_x - 11, image_rect.center().y() - 11, 22, 22))
        painter.drawLine(split_x - 4, image_rect.center().y(), split_x - 1, image_rect.center().y() - 3)
        painter.drawLine(split_x - 4, image_rect.center().y(), split_x - 1, image_rect.center().y() + 3)
        painter.drawLine(split_x + 4, image_rect.center().y(), split_x + 1, image_rect.center().y() - 3)
        painter.drawLine(split_x + 4, image_rect.center().y(), split_x + 1, image_rect.center().y() + 3)
        painter.setPen(QColor("#ffffff"))
        fm = QFontMetrics(painter.font())
        painter.drawText(12, self.height() - 8, tr("After"))
        painter.drawText(self.width() - fm.horizontalAdvance(tr("Before")) - 12, self.height() - 8, tr("Before"))
        painter.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._set_from_x(event.position().x())

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._set_from_x(event.position().x())

    def _set_from_x(self, x: float) -> None:
        self._split = max(0, min(100, round((x / max(1, self.width())) * 100)))
        self.update()


class PreviewPanel(QFrame):
    """Panel for image comparison or extracted video frames and metadata."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("card", "true")
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(14, 14, 14, 14)
        self._root.setSpacing(10)
        self._root.addWidget(text_label(tr("Preview"), role="heading"))
        self._body = QWidget()
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(8)
        self._root.addWidget(self._body, 1)
        self.show_empty(tr("Select an input file to preview the result."))

    def clear_body(self) -> None:
        while self._body_layout.count():
            item = self._body_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    def show_empty(self, message: str) -> None:
        self.clear_body()
        self._body_layout.addStretch(1)
        label = text_label(message, role="muted", wrap=True)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._body_layout.addWidget(label)
        self._body_layout.addStretch(1)

    def show_error(self, message: str) -> None:
        self.show_empty(message)

    def show_preview(self, value: Any) -> None:
        """Display an image converter Preview or video VideoPreview."""
        self.clear_body()
        if hasattr(value, "before") and hasattr(value, "after"):
            self._show_image(value)
        elif hasattr(value, "info") and hasattr(value, "frames"):
            self._show_video(value)
        else:
            self.show_empty(tr("This tool has no preview for the selected file."))

    def _show_image(self, value: Any) -> None:
        compare = CompareView()
        compare.set_images(value.before, value.after)
        self._body_layout.addWidget(compare, 1)
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(0, 100)
        slider.setValue(50)
        slider.valueChanged.connect(compare.set_split)
        self._body_layout.addWidget(slider)
        dims = f"{value.dimensions[0]} × {value.dimensions[1]} px"
        line = QHBoxLayout()
        line.addWidget(text_label(f"{tr('Before')}: {human_size(value.before_size)}", role="muted"))
        line.addStretch(1)
        line.addWidget(text_label(f"{tr('After')}: {human_size(value.after_size)} · {value.fmt.upper()} · {dims}", role="muted"))
        self._body_layout.addLayout(line)
        reduction = reduction_text(value.before_size, value.after_size)
        if reduction:
            self._body_layout.addWidget(text_label(reduction, role="caption"))
        for note in value.notes:
            self._body_layout.addWidget(text_label(note, role="caption", wrap=True))

    def _show_video(self, value: Any) -> None:
        info = value.info
        facts = card(flat=True)
        facts_layout = QVBoxLayout(facts)
        facts_layout.setContentsMargins(0, 0, 0, 0)
        facts_layout.setSpacing(3)
        for name, fact in info.summary_rows():
            facts_layout.addWidget(text_label(f"{name}:  {fact}", role="caption", wrap=True))
        self._body_layout.addWidget(facts)
        if value.total:
            self._body_layout.addWidget(text_label(tr("{:,} frames planned").format(value.total), role="muted"))
        if value.frames:
            strip = QWidget()
            strip_layout = QHBoxLayout(strip)
            strip_layout.setContentsMargins(0, 0, 0, 0)
            strip_layout.setSpacing(8)
            for seconds, image in value.frames:
                thumb = QLabel()
                thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
                thumb.setPixmap(QPixmap.fromImage(_qt_image(image)).scaled(
                    160, 96, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                ))
                stamp = text_label(timecode(seconds), role="caption")
                stamp.setAlignment(Qt.AlignmentFlag.AlignCenter)
                cell = QWidget()
                cell_layout = QVBoxLayout(cell)
                cell_layout.setContentsMargins(0, 0, 0, 0)
                cell_layout.addWidget(thumb)
                cell_layout.addWidget(stamp)
                strip_layout.addWidget(cell)
            strip_layout.addStretch(1)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(strip)
            scroll.setMinimumHeight(130)
            scroll.setMaximumHeight(160)
            self._body_layout.addWidget(scroll)
        else:
            self._body_layout.addWidget(text_label(tr("No preview frames are available."), role="muted"))
        for note in value.notes:
            self._body_layout.addWidget(text_label(note, role="caption", wrap=True))
