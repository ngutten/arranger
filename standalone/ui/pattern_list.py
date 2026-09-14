"""Left panel - pattern and beat pattern lists with drag support."""

import os

from PySide6.QtWidgets import (QFrame, QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
                                QScrollArea, QWidget, QLineEdit, QSizePolicy, QMenu)
from PySide6.QtCore import Qt, QMimeData, Signal
from PySide6.QtGui import QPainter, QColor, QDrag, QFont

from ..state import PALETTE


class PatternList(QFrame):
    """Left panel containing melodic pattern list and beat pattern list."""

    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self.state = app.state
        self.setFixedWidth(260)
        self._drag_data = None
        self._expanded_parents = set()  # parent pattern IDs with variations expanded
        # Dirty-check: skip the (widget-destroying) rebuild when nothing the
        # list DISPLAYS changed — see refresh().
        self._last_sig = None
        self._built_once = False
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        # Melodic patterns section
        hdr = QFrame()
        hdr_layout = QHBoxLayout(hdr)
        hdr_layout.setContentsMargins(0, 0, 0, 0)
        title_label = QLabel('Patterns')
        font = QFont()
        font.setPointSize(10)
        font.setBold(True)
        title_label.setFont(font)
        hdr_layout.addWidget(title_label)
        hdr_layout.addStretch()
        imp_btn = QPushButton('Imp')
        imp_btn.setMaximumWidth(48)
        imp_btn.setToolTip('Import pattern from JSON file')
        imp_btn.clicked.connect(self._import_pattern)
        hdr_layout.addWidget(imp_btn)
        exp_btn = QPushButton('Exp')
        exp_btn.setMaximumWidth(48)
        exp_btn.setToolTip('Export selected pattern to JSON file')
        exp_btn.clicked.connect(self._export_pattern)
        hdr_layout.addWidget(exp_btn)
        new_btn = QPushButton('New')
        new_btn.setMaximumWidth(48)
        new_btn.clicked.connect(self._new_pattern)
        hdr_layout.addWidget(new_btn)
        layout.addWidget(hdr)

        # Pattern scroll area
        self.pat_scroll = QScrollArea()
        self.pat_scroll.setWidgetResizable(True)
        self.pat_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.pat_container = QWidget()
        self.pat_layout = QVBoxLayout(self.pat_container)
        self.pat_layout.setContentsMargins(0, 0, 0, 0)
        self.pat_layout.setSpacing(1)
        self.pat_layout.addStretch()
        self.pat_scroll.setWidget(self.pat_container)
        layout.addWidget(self.pat_scroll, stretch=1)

        # Key info label
        self.key_info = QLabel('')
        font = QFont()
        font.setPointSize(9)
        self.key_info.setFont(font)
        layout.addWidget(self.key_info)

        # Separator
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setFrameShadow(QFrame.Sunken)
        layout.addWidget(sep)

        # Beat patterns section
        bhdr = QFrame()
        bhdr_layout = QHBoxLayout(bhdr)
        bhdr_layout.setContentsMargins(0, 0, 0, 0)
        btitle_label = QLabel('Beat Patterns')
        btitle_label.setFont(font)
        bhdr_layout.addWidget(btitle_label)
        bhdr_layout.addStretch()
        bimp_btn = QPushButton('Imp')
        bimp_btn.setMaximumWidth(48)
        bimp_btn.setToolTip('Import beat pattern from JSON file')
        bimp_btn.clicked.connect(self._import_beat_pattern)
        bhdr_layout.addWidget(bimp_btn)
        bexp_btn = QPushButton('Exp')
        bexp_btn.setMaximumWidth(48)
        bexp_btn.setToolTip('Export selected beat pattern to JSON file')
        bexp_btn.clicked.connect(self._export_beat_pattern)
        bhdr_layout.addWidget(bexp_btn)
        bnew_btn = QPushButton('+ New')
        bnew_btn.setMaximumWidth(48)
        bnew_btn.clicked.connect(self._new_beat_pattern)
        bhdr_layout.addWidget(bnew_btn)
        layout.addWidget(bhdr)

        # Beat pattern scroll area
        self.beat_scroll = QScrollArea()
        self.beat_scroll.setWidgetResizable(True)
        self.beat_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.beat_container = QWidget()
        self.beat_layout = QVBoxLayout(self.beat_container)
        self.beat_layout.setContentsMargins(0, 0, 0, 0)
        self.beat_layout.setSpacing(1)
        self.beat_layout.addStretch()
        self.beat_scroll.setWidget(self.beat_container)
        layout.addWidget(self.beat_scroll, stretch=1)

        # Separator
        sep2 = QFrame()
        sep2.setFrameShape(QFrame.HLine)
        sep2.setFrameShadow(QFrame.Sunken)
        layout.addWidget(sep2)

        # Automation patterns section
        ahdr = QFrame()
        ahdr_layout = QHBoxLayout(ahdr)
        ahdr_layout.setContentsMargins(0, 0, 0, 0)
        atitle_label = QLabel('Automation')
        atitle_label.setFont(font)
        ahdr_layout.addWidget(atitle_label)
        ahdr_layout.addStretch()
        anew_btn = QPushButton('+ New')
        anew_btn.setMaximumWidth(48)
        anew_btn.clicked.connect(self._new_automation_pattern)
        ahdr_layout.addWidget(anew_btn)
        layout.addWidget(ahdr)

        # Automation pattern scroll area
        self.auto_scroll = QScrollArea()
        self.auto_scroll.setWidgetResizable(True)
        self.auto_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.auto_container = QWidget()
        self.auto_layout = QVBoxLayout(self.auto_container)
        self.auto_layout.setContentsMargins(0, 0, 0, 0)
        self.auto_layout.setSpacing(1)
        self.auto_layout.addStretch()
        self.auto_scroll.setWidget(self.auto_container)
        layout.addWidget(self.auto_scroll, stretch=1)

    def _new_pattern(self):
        from ..ops.patterns import add_pattern
        add_pattern(self.state)

    def _new_beat_pattern(self):
        from ..ops.patterns import add_beat_pattern
        add_beat_pattern(self.state)

    def _new_automation_pattern(self):
        """Create new automation pattern via dialog."""
        from ..ui.automation_dialogs import AutomationPatternDialog
        dlg = AutomationPatternDialog(self, self.state)
        if dlg.exec() and dlg.result_pattern:
            self.state.automation_patterns.append(dlg.result_pattern)
            self.state.sel_auto_pat = dlg.result_pattern.id
            self.state.sel_pat = None
            self.state.sel_beat_pat = None
            self.state.notify('automation_pattern_dialog')

    def _list_sig(self):
        """Signature of everything the pattern list DISPLAYS.  Deliberately
        selective (the item widgets show name/length/key/scale/color/etc., NOT
        note contents) so adding or editing notes — which mutates Pattern.notes
        — does not rebuild the list.  See refresh()."""
        s = self.state
        pats = tuple((p.id, p.name, p.length, p.key, p.scale, p.color,
                      getattr(p, 'overlay_mode', None)) for p in s.patterns)
        varis = tuple((v.id, v.name, v.parent_id, getattr(v, 'color', None))
                      for v in s.variations)
        beats = tuple((b.id, b.name, b.length, getattr(b, 'subdivision', None),
                       b.color) for b in s.beat_patterns)
        autos = tuple((a.id, a.name, getattr(a, 'color', None))
                      for a in s.automation_patterns)
        return (pats, varis, beats, autos, s.sel_pat, s.sel_variation,
                s.sel_beat_pat, s.sel_auto_pat, frozenset(self._expanded_parents))

    def refresh(self, force=False):
        """Rebuild pattern lists from state — but only when what the list
        DISPLAYS changed (a signature dirty-check).  The list rebuilds its item
        widgets, so doing it on every note edit was a large slice of the
        editor-side flicker; now an unrelated action leaves the signature
        untouched and skips the rebuild."""
        # Auto-expand parent of selected variation
        if self.state.sel_variation:
            var = self.state.find_variation(self.state.sel_variation)
            if var:
                self._expanded_parents.add(var.parent_id)
        try:
            sig = self._list_sig()
        except Exception:
            sig = object()
        if not force and self._built_once and sig == self._last_sig:
            return
        self._last_sig = sig
        self._built_once = True
        # Suppress paints across the rebuild so the item teardown/recreate
        # (e.g. moving the selection highlight rebuilds every item) paints once,
        # not mid-rebuild — same guard the inspector uses.
        self.setUpdatesEnabled(False)
        try:
            self._render_patterns()
            self._render_beat_patterns()
            self._render_automation_patterns()
            # Key info
            pat = self.state.find_pattern(self.state.sel_pat)
            if pat:
                self.key_info.setText(f'Key: {pat.key} {pat.scale}')
            else:
                self.key_info.setText('')
            lay = self.layout()
            if lay is not None:
                lay.activate()
        finally:
            self.setUpdatesEnabled(True)

    def _render_patterns(self):
        # Clear existing widgets except stretch
        while self.pat_layout.count() > 1:
            item = self.pat_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

        for pat in self.state.patterns:
            item = PatternItem(self, pat, self.state.sel_pat == pat.id)
            self.pat_layout.insertWidget(self.pat_layout.count() - 1, item)
            # Collapsible variation list
            child_vars = self.state.variations_of(pat.id)
            if child_vars:
                expanded = pat.id in self._expanded_parents
                toggle = VariationToggle(self, pat.id, len(child_vars), expanded)
                self.pat_layout.insertWidget(self.pat_layout.count() - 1, toggle)
                if expanded:
                    for var in child_vars:
                        vitem = VariationItem(self, var, pat, self.state.sel_variation == var.id)
                        self.pat_layout.insertWidget(self.pat_layout.count() - 1, vitem)

    def _render_beat_patterns(self):
        # Clear existing widgets except stretch
        while self.beat_layout.count() > 1:
            item = self.beat_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

        if not self.state.beat_patterns:
            lbl = QLabel('No beat patterns')
            lbl.setStyleSheet('color: #666;')
            font = QFont()
            font.setPointSize(9)
            lbl.setFont(font)
            lbl.setAlignment(Qt.AlignCenter)
            self.beat_layout.insertWidget(0, lbl)
            return

        for pat in self.state.beat_patterns:
            item = BeatPatternItem(self, pat, self.state.sel_beat_pat == pat.id)
            self.beat_layout.insertWidget(self.beat_layout.count() - 1, item)

    def _render_automation_patterns(self):
        # Clear existing widgets except stretch
        while self.auto_layout.count() > 1:
            item = self.auto_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

        if not self.state.automation_patterns:
            lbl = QLabel('No automation')
            lbl.setStyleSheet('color: #666;')
            font = QFont()
            font.setPointSize(9)
            lbl.setFont(font)
            lbl.setAlignment(Qt.AlignCenter)
            self.auto_layout.insertWidget(0, lbl)
            return

        for pat in self.state.automation_patterns:
            item = AutomationPatternItem(self, pat, self.state.sel_auto_pat == pat.id)
            self.auto_layout.insertWidget(self.auto_layout.count() - 1, item)

    def _select_pat(self, pid):
        self.state.sel_pat = pid
        self.state.sel_beat_pat = None
        self.state.sel_auto_pat = None
        self.state.sel_variation = None
        # Clear piano roll selection when selecting pattern
        self.app.piano_roll.clear_selection()
        # Clear arrangement selection when selecting pattern
        self.app.arrangement.selected_placements = []
        self.app.arrangement.selected_beat_placements = []
        self.state.notify('sel_pat')

    def _select_beat_pat(self, pid):
        self.state.sel_beat_pat = pid
        self.state.sel_pat = None
        self.state.sel_auto_pat = None
        # Clear piano roll selection when selecting beat pattern
        self.app.piano_roll.clear_selection()
        # Clear arrangement selection when selecting pattern
        self.app.arrangement.selected_placements = []
        self.app.arrangement.selected_beat_placements = []
        self.state.notify('sel_beat_pat')

    def _select_auto_pat(self, pid):
        self.state.sel_auto_pat = pid
        self.state.sel_pat = None
        self.state.sel_beat_pat = None
        # Clear piano roll selection when selecting automation pattern
        self.app.piano_roll.clear_selection()
        # Clear arrangement selection when selecting pattern
        self.app.arrangement.selected_placements = []
        self.app.arrangement.selected_beat_placements = []
        self.state.notify('sel_auto_pat')

    def _select_variation(self, vid):
        if self.state.sel_variation == vid:
            return
        self.state.sel_variation = vid
        self.state.sel_pat = None
        self.state.sel_beat_pat = None
        self.state.sel_auto_pat = None
        # Auto-expand parent
        var = self.state.find_variation(vid)
        if var:
            self._expanded_parents.add(var.parent_id)
        self.app.piano_roll.clear_selection()
        self.app.arrangement.selected_placements = []
        self.app.arrangement.selected_beat_placements = []
        self.state.notify('sel_variation')

    def _new_variation(self, parent_id):
        from ..ops.variations import create_variation
        var = create_variation(self.state, parent_id)
        if var:
            self._expanded_parents.add(parent_id)
            self._select_variation(var.id)
            self.state.notify('new_variation')

    def _toggle_variations(self, parent_id):
        if parent_id in self._expanded_parents:
            self._expanded_parents.discard(parent_id)
        else:
            self._expanded_parents.add(parent_id)
        self.refresh()

    def _flatten_variation(self, vid):
        from ..ops.variations import flatten_variation
        flatten_variation(self.state, vid)
        self.state.sel_variation = None
        self.state.notify('flatten_variation')

    def _del_variation(self, vid):
        from ..ops.variations import delete_variation
        delete_variation(self.state, vid)
        self.state.notify('delete_variation')

    def _del_pat(self, pid):
        # Check for child variations
        child_vars = self.state.variations_of(pid)
        if child_vars:
            from PySide6.QtWidgets import QMessageBox
            msg = QMessageBox(self)
            msg.setWindowTitle('Delete Pattern')
            msg.setText(f'This pattern has {len(child_vars)} variation(s).')
            msg.setInformativeText('What would you like to do?')
            delete_all = msg.addButton('Delete All', QMessageBox.DestructiveRole)
            make_unique = msg.addButton('Make Unique', QMessageBox.ActionRole)
            msg.addButton(QMessageBox.Cancel)
            msg.exec()
            clicked = msg.clickedButton()
            if clicked == delete_all:
                from ..ops.variations import delete_pattern_with_variations
                delete_pattern_with_variations(self.state, pid, 'delete_all')
                self.state.notify('delete_pattern')
            elif clicked == make_unique:
                from ..ops.variations import delete_pattern_with_variations
                delete_pattern_with_variations(self.state, pid, 'make_unique')
                self.state.notify('delete_pattern')
            return
        from ..ops.patterns import delete_pattern
        delete_pattern(self.state, pid)

    def _dup_pat(self, pid):
        from ..ops.patterns import duplicate_pattern
        duplicate_pattern(self.state, pid)

    def _del_beat_pat(self, pid):
        from ..ops.patterns import delete_beat_pattern
        delete_beat_pattern(self.state, pid)

    def _dup_beat_pat(self, pid):
        from ..ops.patterns import duplicate_beat_pattern
        duplicate_beat_pattern(self.state, pid)

    def _del_auto_pat(self, pid):
        """Delete automation pattern."""
        pat = self.state.find_automation_pattern(pid)
        if not pat:
            return
        self.state.automation_patterns = [p for p in self.state.automation_patterns if p.id != pid]
        if self.state.sel_auto_pat == pid:
            self.state.sel_auto_pat = None
        self.state.notify('del_auto_pat')

    def _dup_auto_pat(self, pid):
        """Duplicate automation pattern."""
        pat = self.state.find_automation_pattern(pid)
        if not pat:
            return
        from ..state import AutomationPattern, AutomationPoint
        new_id = self.state.new_id()
        new_pat = AutomationPattern(
            id=new_id,
            name=f'{pat.name} copy',
            length=pat.length,
            color=pat.color,
            points=[AutomationPoint(p.time, p.value, p.curve) for p in pat.points],
            min_value=pat.min_value,
            max_value=pat.max_value
        )
        self.state.automation_patterns.append(new_pat)
        self.state.sel_auto_pat = new_id
        self.state.sel_pat = None
        self.state.sel_beat_pat = None
        self.state.notify('dup_auto_pat')

    def _edit_auto_pat(self, pid):
        """Edit automation pattern via dialog."""
        pat = self.state.find_automation_pattern(pid)
        if not pat:
            return
        from ..ui.automation_dialogs import AutomationPatternDialog
        dlg = AutomationPatternDialog(self, self.state, pattern=pat)
        if dlg.exec():
            self.state.notify('automation_pattern_dialog')

    # ---- Pattern import / export ----

    def _export_pattern(self):
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        from ..ops.project_io import export_pattern
        pat = self.state.find_pattern(self.state.sel_pat)
        if not pat:
            QMessageBox.warning(self, 'Export', 'No melodic pattern selected.')
            return
        safe_name = pat.name.replace(' ', '_').replace('/', '_')
        start_dir = self.app.settings.get_recent_dir('patterns')
        default_name = os.path.join(start_dir, f'{safe_name}.json') if start_dir else f'{safe_name}.json'
        path, _ = QFileDialog.getSaveFileName(
            self, 'Export Pattern', default_name,
            'Pattern files (*.json);;All files (*.*)', options=QFileDialog.Option.DontUseNativeDialog)
        if path:
            self.app.settings.set_recent_dir('patterns', path)
            export_pattern(pat, path)

    def _export_beat_pattern(self):
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        from ..ops.project_io import export_beat_pattern
        pat = self.state.find_beat_pattern(self.state.sel_beat_pat)
        if not pat:
            QMessageBox.warning(self, 'Export', 'No beat pattern selected.')
            return
        safe_name = pat.name.replace(' ', '_').replace('/', '_')
        start_dir = self.app.settings.get_recent_dir('patterns')
        default_name = os.path.join(start_dir, f'{safe_name}.json') if start_dir else f'{safe_name}.json'
        path, _ = QFileDialog.getSaveFileName(
            self, 'Export Beat Pattern', default_name,
            'Pattern files (*.json);;All files (*.*)', options=QFileDialog.Option.DontUseNativeDialog)
        if path:
            self.app.settings.set_recent_dir('patterns', path)
            export_beat_pattern(pat, path)

    def _import_pattern(self):
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        from ..ops.project_io import import_pattern
        path, _ = QFileDialog.getOpenFileName(
            self, 'Import Pattern', self.app.settings.get_recent_dir('patterns'),
            'Pattern files (*.json);;All files (*.*)', options=QFileDialog.Option.DontUseNativeDialog)
        if path:
            self.app.settings.set_recent_dir('patterns', path)
            try:
                import_pattern(self.state, path)
            except ValueError as e:
                QMessageBox.warning(self, 'Import Error', str(e))
            except Exception as e:
                QMessageBox.critical(self, 'Import Error', f'Failed to load: {e}')

    def _import_beat_pattern(self):
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        from ..ops.project_io import import_beat_pattern
        path, _ = QFileDialog.getOpenFileName(
            self, 'Import Beat Pattern', self.app.settings.get_recent_dir('patterns'),
            'Pattern files (*.json);;All files (*.*)', options=QFileDialog.Option.DontUseNativeDialog)
        if path:
            self.app.settings.set_recent_dir('patterns', path)
            try:
                import_beat_pattern(self.state, path)
            except ValueError as e:
                QMessageBox.warning(self, 'Import Error', str(e))
            except Exception as e:
                QMessageBox.critical(self, 'Import Error', f'Failed to load: {e}')


class PatternItem(QFrame):
    """Single pattern item in the list."""

    def __init__(self, parent_list, pattern, selected):
        super().__init__(parent_list)
        self.parent_list = parent_list
        self.pattern = pattern
        self.setFrameStyle(QFrame.Box if selected else QFrame.NoFrame)
        self.setCursor(Qt.PointingHandCursor)
        self.drag_start_pos = None
        self.drag_timer = None
        
        bg_color = '#1e2a4a' if selected else '#16213e'
        border_color = '#e94560' if selected else '#16213e'
        self.setStyleSheet(f'background-color: {bg_color}; border: 1px solid {border_color};')

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 4, 4)
        layout.setSpacing(4)

        # Color dot
        dot_widget = ColorDot(pattern.color)
        dot_widget.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(dot_widget)

        # Text container with two lines
        text_container = QWidget()
        text_container.setStyleSheet('background-color: transparent; border: none;')
        text_container.setAttribute(Qt.WA_TransparentForMouseEvents)
        text_layout = QVBoxLayout(text_container)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(0)
        
        # Name on first line
        name_label = QLabel(pattern.name)
        name_label.setStyleSheet('color: #eee; background-color: transparent; border: none;')
        name_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        # Prevent text from expanding and enable elision
        name_label.setWordWrap(False)
        name_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        name_font = QFont()
        name_font.setPointSize(9)
        name_label.setFont(name_font)
        text_layout.addWidget(name_label)
        
        # Details on second line (smaller font)
        info = f'{pattern.length}b · {pattern.key} {pattern.scale}'
        info_label = QLabel(info)
        info_label.setStyleSheet('color: #888; background-color: transparent; border: none;')
        info_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        info_font = QFont()
        info_font.setPointSize(7)
        info_label.setFont(info_font)
        text_layout.addWidget(info_label)
        
        layout.addWidget(text_container, stretch=1)

        # Overlay mode button
        overlay_btn = QPushButton(self._overlay_symbol(pattern.overlay_mode))
        overlay_btn.setStyleSheet('background-color: transparent; color: #aaa; border: 1px solid #555; font-size: 14px; padding: 2px;')
        overlay_btn.setFixedWidth(26)
        overlay_btn.setToolTip(self._overlay_tooltip(pattern.overlay_mode))
        overlay_btn.clicked.connect(lambda: self._toggle_overlay(pattern.id))
        layout.addWidget(overlay_btn)
        self.overlay_btn = overlay_btn

        # Action buttons - fixed width container so buttons don't get pushed off
        btn_frame = QFrame()
        btn_frame.setStyleSheet('background-color: transparent; border: none;')
        btn_frame.setFixedWidth(110)
        btn_layout = QHBoxLayout(btn_frame)
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(2)

        # Variation button
        var_btn = QPushButton('V')
        var_btn.setStyleSheet('background-color: transparent; color: #4a90e2; border: 1px solid #555; font-size: 12px; padding: 2px;')
        var_btn.setFixedWidth(26)
        var_btn.setToolTip('Create variation')
        var_btn.clicked.connect(lambda: parent_list._new_variation(pattern.id))
        btn_layout.addWidget(var_btn)

        # Copy button (overlapping squares icon)
        dup_btn = QPushButton('⧉')
        dup_btn.setStyleSheet('background-color: transparent; color: #aaa; border: 1px solid #555; font-size: 16px; padding: 2px;')
        dup_btn.setFixedWidth(26)
        dup_btn.setToolTip('Duplicate pattern')
        dup_btn.clicked.connect(lambda: parent_list._dup_pat(pattern.id))
        btn_layout.addWidget(dup_btn)

        # Edit button (quill/pen icon)
        edit_btn = QPushButton('✎')
        edit_btn.setStyleSheet('background-color: transparent; color: #aaa; border: 1px solid #555; font-size: 16px; padding: 2px;')
        edit_btn.setFixedWidth(26)
        edit_btn.setToolTip('Edit pattern')
        edit_btn.clicked.connect(lambda: parent_list.app.show_pattern_dialog(pattern.id))
        btn_layout.addWidget(edit_btn)

        # Delete button
        del_btn = QPushButton('✕')
        del_btn.setStyleSheet('background-color: transparent; color: #aaa; border: 1px solid #555; font-size: 16px; padding: 2px;')
        del_btn.setFixedWidth(26)
        del_btn.setToolTip('Delete pattern')
        del_btn.clicked.connect(lambda: parent_list._del_pat(pattern.id))
        btn_layout.addWidget(del_btn)

        layout.addWidget(btn_frame)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.parent_list._select_pat(self.pattern.id)

    def _overlay_symbol(self, mode):
        """Get symbol for overlay mode."""
        if mode == 'off':
            return '○'  # Empty circle
        elif mode == 'playing':
            return '◐'  # Half-filled circle
        else:  # 'always'
            return '●'  # Filled circle
    
    def _overlay_tooltip(self, mode):
        """Get tooltip for overlay mode."""
        if mode == 'off':
            return 'Overlay: Off (click to set Playing)'
        elif mode == 'playing':
            return 'Overlay: When Playing (click to set Always)'
        else:  # 'always'
            return 'Overlay: Always On (click to set Off)'
    
    def _toggle_overlay(self, pattern_id):
        """Cycle through overlay modes."""
        pat = self.parent_list.state.find_pattern(pattern_id)
        if not pat:
            return
        
        # Cycle: off -> playing -> always -> off
        modes = ['off', 'playing', 'always']
        current_idx = modes.index(pat.overlay_mode) if pat.overlay_mode in modes else 1
        next_idx = (current_idx + 1) % len(modes)
        pat.overlay_mode = modes[next_idx]
        
        # Update button
        self.overlay_btn.setText(self._overlay_symbol(pat.overlay_mode))
        self.overlay_btn.setToolTip(self._overlay_tooltip(pat.overlay_mode))
        
        # Notify state change to trigger piano roll refresh
        self.parent_list.state.notify('overlay_mode')


class BeatPatternItem(QFrame):
    """Single beat pattern item in the list."""

    def __init__(self, parent_list, pattern, selected):
        super().__init__(parent_list)
        self.parent_list = parent_list
        self.pattern = pattern
        self.setFrameStyle(QFrame.Box if selected else QFrame.NoFrame)
        self.setCursor(Qt.PointingHandCursor)
        self.drag_start_pos = None
        self.drag_timer = None
        
        bg_color = '#1e2a4a' if selected else '#16213e'
        border_color = '#e94560' if selected else '#16213e'
        self.setStyleSheet(f'background-color: {bg_color}; border: 1px solid {border_color};')

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 4, 4)
        layout.setSpacing(4)

        # Color dot
        dot_widget = ColorDot(pattern.color)
        dot_widget.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(dot_widget)

        # Text container with two lines
        text_container = QWidget()
        text_container.setStyleSheet('background-color: transparent; border: none;')
        text_container.setAttribute(Qt.WA_TransparentForMouseEvents)
        text_layout = QVBoxLayout(text_container)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(0)
        
        # Name on first line
        name_label = QLabel(pattern.name)
        name_label.setStyleSheet('color: #eee; background-color: transparent; border: none;')
        name_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        # Prevent text from expanding and enable elision
        name_label.setWordWrap(False)
        name_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        name_font = QFont()
        name_font.setPointSize(9)
        name_label.setFont(name_font)
        text_layout.addWidget(name_label)
        
        # Details on second line (smaller font)
        info = f'{pattern.length}b · ÷{pattern.subdivision}'
        info_label = QLabel(info)
        info_label.setStyleSheet('color: #888; background-color: transparent; border: none;')
        info_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        info_font = QFont()
        info_font.setPointSize(7)
        info_label.setFont(info_font)
        text_layout.addWidget(info_label)
        
        layout.addWidget(text_container, stretch=1)

        # Action buttons - fixed width container so buttons don't get pushed off
        btn_frame = QFrame()
        btn_frame.setStyleSheet('background-color: transparent; border: none;')
        btn_frame.setFixedWidth(84)
        btn_layout = QHBoxLayout(btn_frame)
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(2)

        # Copy button (overlapping squares icon) - with visible border for debugging
        dup_btn = QPushButton('⧉')
        dup_btn.setStyleSheet('background-color: transparent; color: #aaa; border: 1px solid #555; font-size: 16px; padding: 2px;')
        dup_btn.setFixedWidth(26)
        dup_btn.setToolTip('Duplicate pattern')
        dup_btn.clicked.connect(lambda: parent_list._dup_beat_pat(pattern.id))
        btn_layout.addWidget(dup_btn)

        # Edit button (quill/pen icon)
        edit_btn = QPushButton('✎')
        edit_btn.setStyleSheet('background-color: transparent; color: #aaa; border: 1px solid #555; font-size: 16px; padding: 2px;')
        edit_btn.setFixedWidth(26)
        edit_btn.setToolTip('Edit pattern')
        edit_btn.clicked.connect(lambda: parent_list.app.show_beat_pattern_dialog(pattern.id))
        btn_layout.addWidget(edit_btn)

        # Delete button
        del_btn = QPushButton('✕')
        del_btn.setStyleSheet('background-color: transparent; color: #aaa; border: 1px solid #555; font-size: 16px; padding: 2px;')
        del_btn.setFixedWidth(26)
        del_btn.setToolTip('Delete pattern')
        del_btn.clicked.connect(lambda: parent_list._del_beat_pat(pattern.id))
        btn_layout.addWidget(del_btn)

        layout.addWidget(btn_frame)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.parent_list._select_beat_pat(self.pattern.id)


class AutomationPatternItem(QFrame):
    """Single automation pattern item in the list."""

    def __init__(self, parent_list, pattern, selected):
        super().__init__(parent_list)
        self.parent_list = parent_list
        self.pattern = pattern
        self.setFrameStyle(QFrame.Box if selected else QFrame.NoFrame)
        self.setCursor(Qt.PointingHandCursor)
        self.drag_start_pos = None  # For drag tracking
        
        bg_color = '#1e2a4a' if selected else '#16213e'
        border_color = '#4a90e2' if selected else '#16213e'  # Blue for automation
        self.setStyleSheet(f'background-color: {bg_color}; border: 1px solid {border_color};')

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 4, 4)
        layout.setSpacing(4)

        # Color dot
        dot_widget = ColorDot(pattern.color)
        dot_widget.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(dot_widget)

        # Text container with two lines
        text_container = QWidget()
        text_container.setStyleSheet('background-color: transparent; border: none;')
        text_container.setAttribute(Qt.WA_TransparentForMouseEvents)
        text_layout = QVBoxLayout(text_container)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(0)
        
        # Name on first line
        name_label = QLabel(pattern.name)
        name_label.setStyleSheet('color: #eee; background-color: transparent; border: none;')
        name_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        name_label.setWordWrap(False)
        name_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        name_font = QFont()
        name_font.setPointSize(9)
        name_label.setFont(name_font)
        text_layout.addWidget(name_label)
        
        # Details on second line (smaller font)
        info = f'{pattern.length}b · {pattern.min_value:.1f}–{pattern.max_value:.1f}'
        info_label = QLabel(info)
        info_label.setStyleSheet('color: #888; background-color: transparent; border: none;')
        info_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        info_font = QFont()
        info_font.setPointSize(7)
        info_label.setFont(info_font)
        text_layout.addWidget(info_label)
        
        layout.addWidget(text_container, stretch=1)

        # Action buttons
        btn_frame = QFrame()
        btn_frame.setStyleSheet('background-color: transparent; border: none;')
        btn_frame.setFixedWidth(84)
        btn_layout = QHBoxLayout(btn_frame)
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(2)

        # Edit button
        edit_btn = QPushButton('✎')
        edit_btn.setStyleSheet('background-color: transparent; color: #aaa; border: 1px solid #555; font-size: 16px; padding: 2px;')
        edit_btn.setFixedWidth(26)
        edit_btn.setToolTip('Edit pattern properties')
        edit_btn.clicked.connect(lambda: parent_list._edit_auto_pat(pattern.id))
        btn_layout.addWidget(edit_btn)

        # Duplicate button
        dup_btn = QPushButton('⧉')
        dup_btn.setStyleSheet('background-color: transparent; color: #aaa; border: 1px solid #555; font-size: 16px; padding: 2px;')
        dup_btn.setFixedWidth(26)
        dup_btn.setToolTip('Duplicate pattern')
        dup_btn.clicked.connect(lambda: parent_list._dup_auto_pat(pattern.id))
        btn_layout.addWidget(dup_btn)

        # Delete button
        del_btn = QPushButton('×')
        del_btn.setStyleSheet('background-color: transparent; color: #e94560; border: 1px solid #555; font-size: 18px; padding: 2px;')
        del_btn.setFixedWidth(26)
        del_btn.setToolTip('Delete pattern')
        del_btn.clicked.connect(lambda: parent_list._del_auto_pat(pattern.id))
        btn_layout.addWidget(del_btn)

        layout.addWidget(btn_frame)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag_start_pos = event.pos()
            self.parent_list._select_auto_pat(self.pattern.id)

    def mouseMoveEvent(self, event):
        if not (event.buttons() & Qt.LeftButton):
            return
        if not self.drag_start_pos:
            return
        # Start drag if moved far enough
        if (event.pos() - self.drag_start_pos).manhattanLength() < 10:
            return
        
        drag = QDrag(self)
        mime = QMimeData()
        mime.setText(f'automation_pattern:{self.pattern.id}')
        drag.setMimeData(mime)
        drag.exec(Qt.CopyAction)


class VariationToggle(QFrame):
    """Small clickable row to expand/collapse the variation list below a parent."""

    def __init__(self, parent_list, parent_id, count, expanded):
        super().__init__(parent_list)
        self.parent_list = parent_list
        self.parent_id = parent_id
        self.setCursor(Qt.PointingHandCursor)
        self.setStyleSheet('background-color: #16213e; border: none;')

        layout = QHBoxLayout(self)
        layout.setContentsMargins(22, 0, 4, 0)
        layout.setSpacing(4)

        symbol = '\u2212' if expanded else '+'  # minus sign or plus
        suffix = 's' if count != 1 else ''
        label = QLabel(f'[{symbol}] {count} variation{suffix}')
        label.setStyleSheet('color: #4a90e2; background-color: transparent; border: none;')
        label.setAttribute(Qt.WA_TransparentForMouseEvents)
        font = QFont()
        font.setPointSize(7)
        label.setFont(font)
        layout.addWidget(label)
        layout.addStretch()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.parent_list._toggle_variations(self.parent_id)


class VariationItem(QFrame):
    """Compact variation item displayed indented below its parent pattern."""

    def __init__(self, parent_list, variation, parent_pat, selected):
        super().__init__(parent_list)
        self.parent_list = parent_list
        self.variation = variation
        self.setCursor(Qt.PointingHandCursor)
        self._renaming = False

        bg_color = '#1e2a4a' if selected else '#16213e'
        border_color = '#4a90e2' if selected else '#16213e'
        self.setStyleSheet(f'background-color: {bg_color}; border: 1px solid {border_color};')

        layout = QHBoxLayout(self)
        layout.setContentsMargins(28, 1, 4, 1)
        layout.setSpacing(4)

        # Color dot
        dot_widget = ColorDot(variation.color)
        dot_widget.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(dot_widget)

        # Name label (single line, compact)
        self.name_label = QLabel(variation.name)
        self.name_label.setStyleSheet('color: #ccc; background-color: transparent; border: none; font-style: italic;')
        self.name_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.name_label.setWordWrap(False)
        self.name_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        name_font = QFont()
        name_font.setPointSize(8)
        name_font.setItalic(True)
        self.name_label.setFont(name_font)
        layout.addWidget(self.name_label, stretch=1)

        # Inline rename editor (hidden)
        self.name_edit = QLineEdit(variation.name)
        self.name_edit.setStyleSheet('color: #eee; background-color: #0a1628; border: 1px solid #4a90e2; padding: 0px 2px;')
        self.name_edit.setFont(name_font)
        self.name_edit.hide()
        self.name_edit.editingFinished.connect(self._finish_rename)
        layout.addWidget(self.name_edit, stretch=1)

        # Buttons (compact)
        btn_frame = QFrame()
        btn_frame.setStyleSheet('background-color: transparent; border: none;')
        btn_frame.setFixedWidth(50)
        btn_layout = QHBoxLayout(btn_frame)
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(2)

        flat_btn = QPushButton('F')
        flat_btn.setStyleSheet('background-color: transparent; color: #aaa; border: 1px solid #555; font-size: 11px; padding: 1px;')
        flat_btn.setFixedSize(22, 18)
        flat_btn.setToolTip('Flatten to independent pattern')
        flat_btn.clicked.connect(lambda: parent_list._flatten_variation(variation.id))
        btn_layout.addWidget(flat_btn)

        del_btn = QPushButton('\u2715')
        del_btn.setStyleSheet('background-color: transparent; color: #aaa; border: 1px solid #555; font-size: 13px; padding: 1px;')
        del_btn.setFixedSize(22, 18)
        del_btn.setToolTip('Delete variation')
        del_btn.clicked.connect(lambda: parent_list._del_variation(variation.id))
        btn_layout.addWidget(del_btn)

        layout.addWidget(btn_frame)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.parent_list._select_variation(self.variation.id)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._start_rename()

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        rename_act = menu.addAction('Rename')
        flatten_act = menu.addAction('Flatten')
        delete_act = menu.addAction('Delete')
        action = menu.exec(event.globalPos())
        if action == rename_act:
            self._start_rename()
        elif action == flatten_act:
            self.parent_list._flatten_variation(self.variation.id)
        elif action == delete_act:
            self.parent_list._del_variation(self.variation.id)

    def _start_rename(self):
        self._renaming = True
        self.name_label.hide()
        self.name_edit.setText(self.variation.name)
        self.name_edit.show()
        self.name_edit.setFocus()
        self.name_edit.selectAll()

    def _finish_rename(self):
        if not self._renaming:
            return
        self._renaming = False
        new_name = self.name_edit.text().strip()
        if new_name:
            self.variation.name = new_name
        self.name_edit.hide()
        self.name_label.setText(self.variation.name)
        self.name_label.show()


class ColorDot(QWidget):
    """Small circular color indicator."""

    def __init__(self, color):
        super().__init__()
        self.color = QColor(color)
        self.setFixedSize(12, 12)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(self.color)
        painter.drawEllipse(2, 2, 8, 8)
