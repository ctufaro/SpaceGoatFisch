"""Local desktop capture controls. Region picker reused from the original server."""
from itertools import islice
import json
import os
import sys
import threading
import webbrowser


def launch_gui(service, host, port, server=None, smoke=False):
    from PySide6.QtCore import Qt, QTimer, QRect, QPoint
    from PySide6.QtGui import QPainter, QColor, QPen
    from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
                                  QLabel, QPushButton, QTextEdit, QLineEdit, QCheckBox, QSpinBox, QDoubleSpinBox,
                                  QComboBox, QFormLayout, QMessageBox, QDialog)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName('Fisch Event Hub')
    app.setStyleSheet('QWidget{background:#101e29;color:#e4f5f6;font-size:13px} QPushButton{background:#176375;border:0;border-radius:6px;padding:9px} QPushButton:disabled{background:#33414b} QLineEdit,QTextEdit,QComboBox,QSpinBox,QDoubleSpinBox{background:#192e3e;border:1px solid #365064;border-radius:4px;padding:5px}')

    class Selector(QDialog):
        def __init__(self, image):
            super().__init__()
            self.image = image
            self.origin = self.end = QPoint()
            self.selected = None
            self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
            self.resize(image.size())
            self.setCursor(Qt.CursorShape.CrossCursor)

        def paintEvent(self, event):
            painter = QPainter(self)
            painter.drawPixmap(self.rect(), self.image)
            painter.fillRect(self.rect(), QColor(0, 0, 0, 60))
            painter.setPen(QPen(QColor("#7effbe"), 2))
            painter.drawRect(QRect(self.origin, self.end).normalized())
            painter.drawText(20, 30, "Drag around complete chat messages. Escape cancels.")

        def mousePressEvent(self, event):
            self.origin = self.end = event.position().toPoint()

        def mouseMoveEvent(self, event):
            self.end = event.position().toPoint()
            self.update()

        def mouseReleaseEvent(self, event):
            self.end = event.position().toPoint()
            self.selected = QRect(self.origin, self.end).normalized().intersected(self.rect())
            self.accept()

        def keyPressEvent(self, event):
            if event.key() == Qt.Key.Key_Escape:
                self.reject()

    class Window(QMainWindow):
        def __init__(self):
            super().__init__()
            self.setWindowTitle('Fisch Event Hub')
            self.resize(1040,760)
            widget = QWidget()
            self.setCentralWidget(widget)
            layout = QVBoxLayout(widget)
            title = QLabel('FISCH EVENT HUB')
            title.setStyleSheet('font-size:23px;font-weight:700;color:#7ce6c6;padding:10px')
            layout.addWidget(title)
            controls = QHBoxLayout()
            layout.addLayout(controls)
            self.monitor = QComboBox()
            for i,screen in enumerate(app.screens()):
                self.monitor.addItem(f'Monitor {i+1}: {screen.name()}')
            controls.addWidget(self.monitor)
            self.pick_button = QPushButton('Select Chat Region')
            self.pick_button.clicked.connect(self.pick)
            controls.addWidget(self.pick_button)
            self.start_button = QPushButton('Start Monitoring')
            self.start_button.clicked.connect(self.start)
            controls.addWidget(self.start_button)
            self.stop_button = QPushButton('Stop Monitoring')
            self.stop_button.clicked.connect(lambda:service.stop())
            controls.addWidget(self.stop_button)
            self.preview_button = QPushButton('Test OCR')
            self.preview_button.clicked.connect(self.test_preview)
            controls.addWidget(self.preview_button)
            self.preview_worker = None
            self.region = QLabel()
            layout.addWidget(self.region)
            settings = service.config.snapshot()
            form = QFormLayout()
            layout.addLayout(form)
            self.engine = QComboBox()
            self.engine.addItems(['tesseract','rapidocr','hybrid'])
            self.engine.setCurrentText(settings['ocr_engine'])
            form.addRow('OCR engine',self.engine)
            self.preprocessing = QComboBox()
            self.preprocessing.addItems(['Contrast','Color','Threshold','Grayscale','Red','Green','Blue'])
            self.preprocessing.setCurrentText(settings['preprocessing'])
            form.addRow('Preprocessing',self.preprocessing)
            self.interval = QDoubleSpinBox()
            self.interval.setRange(.2,3600)
            self.interval.setValue(settings['capture_interval'])
            form.addRow('Capture interval (seconds)',self.interval)
            self.tesseract = QLineEdit(settings['tesseract_path'])
            self.tesseract.setPlaceholderText('Automatic discovery; source installs need Tesseract with English data')
            form.addRow('Tesseract executable',self.tesseract)
            self.debug = QCheckBox('Keep bounded OCR/image debug history in memory')
            self.debug.setChecked(settings['debug'])
            form.addRow(self.debug)
            self.save_button = QPushButton('Save reader settings')
            self.save_button.clicked.connect(self.save_settings)
            form.addRow(self.save_button)
            url = QLineEdit(f'http://{host}:{port}')
            url.setReadOnly(True)
            form.addRow('Server URL (use laptop LAN IP on remote PC)',url)
            open_client = QPushButton('Open reference client')
            open_client.clicked.connect(lambda:webbrowser.open(f'http://127.0.0.1:{port}/client'))
            layout.addWidget(open_client)
            self.status = QLabel()
            self.status.setWordWrap(True)
            layout.addWidget(self.status)
            layout.addWidget(QLabel('Latest OCR text'))
            self.preview = QTextEdit()
            self.preview.setReadOnly(True)
            self.preview.setMaximumHeight(150)
            layout.addWidget(self.preview)
            layout.addWidget(QLabel('Observed catches / diagnostics'))
            self.log = QTextEdit()
            self.log.setReadOnly(True)
            layout.addWidget(self.log,1)
            self.timer = QTimer(self)
            self.timer.timeout.connect(self.refresh)
            self.timer.start(500)
            self.refresh()

        def pick(self):
            if any(t.is_alive() for t in service.threads):
                QMessageBox.information(self, "Monitoring", "Stop monitoring before changing the chat region.")
                return
            screen = app.screens()[self.monitor.currentIndex()]
            import mss
            # Match Qt screen origin to MSS physical display. Screenshot pixels are
            # mapped proportionally, handling DPI and negative monitor coordinates.
            geometry = screen.geometry()
            with mss.mss() as capture:
                monitors = capture.monitors[1:]
            physical = windows_monitor_rect(screen.name())
            match = next((m for m in monitors if physical and
                          m["left"] == physical[0] and m["top"] == physical[1]), None)
            if match is None:
                # Qt on Windows scales sizes but keeps desktop screen origins.
                # QScreen.name can be an EDID model name, not a \\.\DISPLAY device.
                scale = screen.devicePixelRatio()
                coordinate_matches = [m for m in monitors if
                    m["left"] == geometry.x() and m["top"] == geometry.y() and
                    abs(m["width"] - round(geometry.width()*scale)) <= 2 and
                    abs(m["height"] - round(geometry.height()*scale)) <= 2]
                if len(coordinate_matches) == 1:
                    match = coordinate_matches[0]
            if match is None:
                if len(monitors) != 1:
                    QMessageBox.warning(self, "Monitor mapping", "Cannot safely map this monitor to physical pixels. Check display names and restart after display changes.")
                    return
                match = monitors[0]
            self.hide()
            app.processEvents()
            image = screen.grabWindow(0)
            selector = Selector(image)
            selector.resize(geometry.size())
            selector.move(geometry.topLeft())
            accepted = selector.exec() == QDialog.DialogCode.Accepted
            self.show()
            if accepted and selector.selected:
                r = selector.selected
                sx, sy = match["width"] / geometry.width(), match["height"] / geometry.height()
                region = [match["left"]+round(r.x()*sx), match["top"]+round(r.y()*sy), round(r.width()*sx), round(r.height()*sy)]
                if region[2] < 60 or region[3] < 30:
                    QMessageBox.warning(self, "Region too small", "Select at least 60×30 physical pixels.")
                else:
                    service.config.update({"region": region})

        def save_settings(self):
            if any(t.is_alive() for t in service.threads):
                return
            try:
                service.config.update({'ocr_engine':self.engine.currentText(),'preprocessing':self.preprocessing.currentText(),
                                       'capture_interval':self.interval.value(),'tesseract_path':self.tesseract.text().strip(),
                                       'debug':self.debug.isChecked()})
            except Exception as exc:
                QMessageBox.warning(self,'Settings',str(exc))

        def start(self):
            try:
                self.save_settings()
                service.start()
            except Exception as exc:
                QMessageBox.warning(self,'Cannot start',str(exc))

        def test_preview(self):
            if self.preview_worker and self.preview_worker.is_alive():
                return
            settings = service.config.snapshot()
            if not settings['region']:
                QMessageBox.information(self,'Chat region','Select a chat region first.')
                return
            def read():
                try:
                    import mss
                    import numpy as np
                    from fisch_ocr import make_engine
                    left,top,width,height = settings['region']
                    with mss.mss() as capture:
                        image = np.array(capture.grab({'left':left,'top':top,'width':width,'height':height}))[:,:,:3].copy()
                    result = make_engine(settings,service.make_parser(settings)).read(image)
                    with service.lock:
                        service.preview = '\n'.join(row.text for row in result.rows)
                    service.update(last_error=None)
                except Exception as exc:
                    service.update(last_error=str(exc))
            self.preview_worker = threading.Thread(target=read,daemon=True)
            self.preview_worker.start()

        def refresh(self):
            state = service.status()
            self.region.setText('Chat region: '+str(state['region']))
            listening = server.started if server else True
            self.status.setText(f"HTTP: {'listening' if listening else 'starting / unavailable'} | Capture: {state['capture']} | OCR: {state['ocr']} | Events: {state['retained_events']} | Clients: {state['connected_subscribers']}\n"+(state['last_error'] or ''))
            with service.lock:
                self.preview.setPlainText(service.preview)
            with service.hub.lock:
                recent = list(islice(reversed(service.hub.events),25))
            self.log.setPlainText('\n'.join(f'#{e.event_id} {e.raw_text}' for e in recent)+'\n\n'+state['tracking'])
            busy = any(t.is_alive() for t in service.threads) or bool(self.preview_worker and self.preview_worker.is_alive())
            for control in [self.start_button,self.pick_button,self.preview_button,self.engine,self.preprocessing,self.interval,self.tesseract,self.debug,self.save_button]:
                control.setEnabled(not busy)
            self.stop_button.setEnabled(busy and state['monitoring'])

        def closeEvent(self,event):
            service.stop()
            event.accept()

    window = Window()
    window.show()
    if smoke:
        QTimer.singleShot(700,window.close)
        QTimer.singleShot(1000,app.quit)
    return app.exec()


def windows_monitor_rect(device_name):
    """Get physical desktop coordinates by display device name, never DPI-scaled origins."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    class Info(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("monitor", wintypes.RECT),
                    ("work", wintypes.RECT), ("flags", wintypes.DWORD), ("device", wintypes.WCHAR*32)]
    found = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                      ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    user32 = ctypes.windll.user32
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(Info)]
    @callback_type
    def visit(handle, dc, rect, data):
        info = Info()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(handle, ctypes.byref(info)) and info.device.casefold() == device_name.casefold():
            r = info.monitor
            found.append((r.left, r.top, r.right-r.left, r.bottom-r.top))
        return True
    user32.EnumDisplayMonitors(None, None, visit, 0)
    return found[0] if found else None


