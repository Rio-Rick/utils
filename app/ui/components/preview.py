"""Before/after and video-frame previews."""

from __future__ import annotations

from typing import Any

from PIL import Image
from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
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

    split_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._before = QPixmap()
        self._after = QPixmap()
        self._split = 50
        self._dragging = False
        self.setMinimumHeight(230)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.SplitHCursor)

    def set_images(self, before: Image.Image, after: Image.Image) -> None:
        """Set the preview images."""
        self._before, self._after = QPixmap.fromImage(_qt_image(before)), QPixmap.fromImage(_qt_image(after))
        self.update()

    def set_split(self, percent: int) -> None:
        """Set the exposed after-image area (0..100)."""
        split = max(0, min(100, int(percent)))
        if split != self._split:
            self._split = split
            self.update()

    def _image_rect(self) -> QRectF:
        rect = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        return rect.adjusted(8, 8, -8, -28)

    @staticmethod
    def _fit_rect(pixmap: QPixmap, bounds: QRectF) -> QRectF:
        size = pixmap.size()
        scale = min(bounds.width() / max(1, size.width()), bounds.height() / max(1, size.height()))
        width, height = size.width() * scale, size.height() * scale
        return QRectF(
            bounds.center().x() - width / 2,
            bounds.center().y() - height / 2,
            width,
            height,
        )

    def paintEvent(self, event) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        rect = self.rect().adjusted(2, 2, -2, -2)
        painter.fillRect(rect, QColor("#101319"))
        image_rect = self._image_rect()
        if self._before.isNull() or self._after.isNull():
            painter.setPen(QColor("#9099a8"))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, tr("Preview unavailable"))
            painter.end()
            return
        before_rect = self._fit_rect(self._before, image_rect)
        after_rect = self._fit_rect(self._after, image_rect)
        painter.drawPixmap(before_rect, self._before, QRectF(self._before.rect()))
        split_x = image_rect.left() + image_rect.width() * self._split / 100
        painter.save()
        painter.setClipRect(QRectF(image_rect.left(), image_rect.top(), max(0, split_x - image_rect.left()), image_rect.height()))
        painter.drawPixmap(after_rect, self._after, QRectF(self._after.rect()))
        painter.restore()

        font_metrics = QFontMetrics(painter.font())
        for label, x, align_right in (
            (tr("After"), image_rect.left() + 8, False),
            (tr("Before"), image_rect.right() - 8, True),
        ):
            width = font_metrics.horizontalAdvance(label) + 16
            height = font_metrics.height() + 8
            left = x - width if align_right else x
            label_rect = QRectF(left, image_rect.top() + 8, width, height)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(16, 19, 25, 210))
            painter.drawRoundedRect(label_rect, 5, 5)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(label_rect, Qt.AlignmentFlag.AlignCenter, label)

        painter.setPen(QPen(QColor("#ffffff"), 2))
        painter.drawLine(split_x, image_rect.top(), split_x, image_rect.bottom())
        painter.setPen(QColor("#ffffff"))
        painter.setBrush(QColor("#1c212a"))
        painter.drawEllipse(QRectF(split_x - 11, image_rect.center().y() - 11, 22, 22))
        painter.drawLine(split_x - 4, image_rect.center().y(), split_x - 1, image_rect.center().y() - 3)
        painter.drawLine(split_x - 4, image_rect.center().y(), split_x - 1, image_rect.center().y() + 3)
        painter.drawLine(split_x + 4, image_rect.center().y(), split_x + 1, image_rect.center().y() - 3)
        painter.drawLine(split_x + 4, image_rect.center().y(), split_x + 1, image_rect.center().y() + 3)
        painter.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._set_from_x(event.position().x())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging or event.buttons() & Qt.MouseButton.LeftButton:
            self._set_from_x(event.position().x())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _set_from_x(self, x: float) -> None:
        image_rect = self._image_rect()
        width = max(1.0, image_rect.width())
        split = max(0, min(100, round(((x - image_rect.left()) / width) * 100)))
        if split != self._split:
            self._split = split
            self.update()
            self.split_changed.emit(split)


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
        self._clear_layout(self._body_layout)

    def _clear_layout(self, layout: QLayout) -> None:
        """Hide and schedule deletion of every widget and nested layout item."""
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
                continue
            child_layout = item.layout()
            if child_layout is not None:
                self._clear_layout(child_layout)
                child_layout.deleteLater()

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
        compare.setObjectName("before_after_view")
        compare.set_images(value.before, value.after)
        self._body_layout.addWidget(compare, 1)
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setObjectName("before_after_slider")
        slider.setAccessibleName(tr("Before/after comparison position"))
        slider.setToolTip(tr("Move the divider to compare the original and converted image."))
        slider.setRange(0, 100)
        slider.setValue(50)
        slider.valueChanged.connect(compare.set_split)
        compare.split_changed.connect(slider.setValue)
        self._body_layout.addWidget(slider)
        self._body_layout.addWidget(text_label(
            tr(
                "The converted image is on the left; the original is on the right. Drag the divider or use the slider. "
                "If only quality changes, both sides may look almost identical; compare the sizes below."
            ),
            role="caption",
            wrap=True,
        ))
        before_dims = f"{value.before.width} × {value.before.height} px"
        after_dims = f"{value.dimensions[0]} × {value.dimensions[1]} px"
        before_label = text_label(
            f"{tr('Before')}: {human_size(value.before_size)} · {before_dims}",
            role="muted",
            wrap=True,
        )
        before_label.setObjectName("before_size_label")
        after_label = text_label(
            f"{tr('After')}: {human_size(value.after_size)} · {value.fmt.upper()} · {after_dims}",
            role="muted",
            wrap=True,
        )
        after_label.setObjectName("after_size_label")
        line = QHBoxLayout()
        line.setSpacing(12)
        line.addWidget(before_label, 1)
        line.addWidget(after_label, 1)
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
