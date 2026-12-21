"""Small Qt widgets with bounded rendering and draggable table heights."""
from . import __version__
from die_shift_studio.qt_compat import QtCore, QtGui, QtWidgets as W


class HeightGrip(W.QWidget):
    def __init__(self, table, settings=None, key='table'):
        super().__init__()
        self.table, self.settings, self.key = table, settings, key
        self.drag = None
        self.setFixedHeight(10)
        self.setCursor(getattr(QtCore.Qt, 'CursorShape', QtCore.Qt).SizeVerCursor)
        self.setToolTip('拖动以调整表格高度')
        self.setAccessibleName('调整表格高度')

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setPen(QtGui.QColor('#9aa8b7'))
        center = self.rect().center()
        for offset in (-1, 2):
            painter.drawLine(center.x()-28, center.y()+offset, center.x()+28, center.y()+offset)

    @staticmethod
    def global_y(event):
        return event.globalPosition().y() if hasattr(event, 'globalPosition') else event.globalPos().y()

    def mousePressEvent(self, event):
        if event.button() == getattr(QtCore.Qt, 'MouseButton', QtCore.Qt).LeftButton:
            self.drag = (self.global_y(event), self.table.height())
            event.accept()

    def mouseMoveEvent(self, event):
        if self.drag:
            y, height = self.drag
            self.table.setFixedHeight(max(70, min(1600, round(height + self.global_y(event)-y))))
            event.accept()

    def mouseReleaseEvent(self, event):
        if self.drag:
            self.drag = None
            if self.settings:
                self.settings.setValue('height/'+self.key, self.table.height())
            event.accept()


def table_frame(table, height, settings=None, key='table'):
    frame = W.QWidget()
    layout = W.QVBoxLayout(frame); layout.setContentsMargins(0,0,0,0); layout.setSpacing(0)
    table.setMinimumHeight(0); table.setMaximumHeight(16777215)
    if settings:
        try: height = int(settings.value('height/'+key, height))
        except (ValueError, TypeError): pass
    table.setFixedHeight(max(70, min(1600, height)))
    table.verticalHeader().show()
    grip = HeightGrip(table, settings, key)
    frame.grip = grip
    layout.addWidget(table); layout.addWidget(grip)
    return frame


class ConversationColors(QtGui.QSyntaxHighlighter):
    def highlightBlock(self, text):
        prefix = text[:100]
        color = '#245b96' if 'RealDataAnalyse →' in prefix else '#226b43' if '→ RealDataAnalyse' in prefix else '#a03c32'
        self.setFormat(0, len(text), QtGui.QColor(color))


class _SpinnerRing(W.QWidget):
    """Smooth antialiased circular rotating ring drawn with QPainter."""

    def __init__(self, parent=None, size=48):
        super().__init__(parent)
        self._angle = 0
        self.setFixedSize(size, size)

    def advance(self):
        self._angle = (self._angle + 12) % 360
        self.update()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        hint = getattr(QtGui.QPainter, 'RenderHint', QtGui.QPainter).Antialiasing
        painter.setRenderHint(hint, True)
        margin = 5
        rect = QtCore.QRectF(margin, margin, self.width() - 2 * margin, self.height() - 2 * margin)
        cap = getattr(QtCore.Qt, 'PenCapStyle', QtCore.Qt).RoundCap
        track_pen = QtGui.QPen(QtGui.QColor('#d8e3f0'), 4.5)
        track_pen.setCapStyle(cap)
        painter.setPen(track_pen)
        painter.drawEllipse(rect)
        arc_pen = QtGui.QPen(QtGui.QColor('#1e6bd6'), 4.5)
        arc_pen.setCapStyle(cap)
        painter.setPen(arc_pen)
        painter.drawArc(rect, -self._angle * 16, -260 * 16)
        painter.end()


class LoadingOverlay(W.QWidget):
    """Modal window overlay with circular spinner shown while starting/closing a backend."""

    def __init__(self, parent, *, on_cancel=None):
        super().__init__(parent)
        self._on_cancel = on_cancel
        self._active = False
        self.setAttribute(getattr(QtCore.Qt, 'WidgetAttribute', QtCore.Qt).WA_StyledBackground, True)
        self.setFocusPolicy(getattr(QtCore.Qt, 'FocusPolicy', QtCore.Qt).StrongFocus)
        self.setStyleSheet('LoadingOverlay { background-color: rgba(20, 32, 46, 115); }')
        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.addStretch(1)
        card = W.QFrame(self)
        card.setObjectName('loadingCard')
        card.setStyleSheet(
            'QFrame#loadingCard { background-color: #ffffff; border: 1px solid #cbd7e6; border-radius: 10px; }'
        )
        card.setMinimumWidth(340)
        card.setMaximumWidth(520)
        card_layout = W.QVBoxLayout(card)
        card_layout.setContentsMargins(28, 22, 28, 20)
        card_layout.setSpacing(10)
        align_center = getattr(QtCore.Qt, 'AlignmentFlag', QtCore.Qt).AlignCenter
        self.ring = _SpinnerRing(card, size=48)
        card_layout.addWidget(self.ring, 0, align_center)
        self.title_label = W.QLabel('正在处理后端软件，请稍候…', card)
        self.title_label.setAlignment(align_center)
        self.title_label.setWordWrap(True)
        self.title_label.setStyleSheet('QLabel { color: #142536; font-size: 14px; font-weight: bold; }')
        card_layout.addWidget(self.title_label)
        self.hint_label = W.QLabel('处理期间已暂时锁定参数修改', card)
        self.hint_label.setAlignment(align_center)
        self.hint_label.setStyleSheet('QLabel { color: #5b6d82; font-size: 12px; }')
        card_layout.addWidget(self.hint_label)
        self.cancel_button = W.QPushButton('取消等待', card)
        self.cancel_button.setFixedWidth(110)
        if on_cancel is not None:
            self.cancel_button.clicked.connect(on_cancel)
        card_layout.addWidget(self.cancel_button, 0, align_center)
        outer.addWidget(card, 0, align_center)
        outer.addStretch(1)
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self.ring.advance)
        if parent is not None:
            parent.installEventFilter(self)
            self.setGeometry(parent.rect())
        self.hide()

    @property
    def active(self):
        return self._active

    def start(self, message, *, cancellable=True):
        self._active = True
        self.title_label.setText(str(message or '正在处理后端软件，请稍候…'))
        self.cancel_button.setVisible(bool(cancellable and self._on_cancel is not None))
        if self.parentWidget() is not None:
            self.setGeometry(self.parentWidget().rect())
        self.raise_()
        self.show()
        self.setFocus()
        if not self._timer.isActive():
            self._timer.start()
        self.ring.update()

    def stop(self):
        self._active = False
        if self._timer.isActive():
            self._timer.stop()
        self.hide()

    def eventFilter(self, obj, event):
        if obj is self.parentWidget():
            kinds = getattr(QtCore.QEvent, 'Type', QtCore.QEvent)
            if event.type() == kinds.Resize:
                self.setGeometry(obj.rect())
        return super().eventFilter(obj, event)

    def mousePressEvent(self, event):
        event.accept()

    def mouseReleaseEvent(self, event):
        event.accept()

    def mouseMoveEvent(self, event):
        event.accept()

    def wheelEvent(self, event):
        event.accept()

    def keyPressEvent(self, event):
        event.accept()
