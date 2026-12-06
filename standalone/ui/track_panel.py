"""Right panel - track settings, soundfont info, placement settings, beat kit."""

from PySide6.QtWidgets import (QFrame, QWidget, QScrollArea, QLabel, QPushButton,
                                QLineEdit, QSpinBox, QComboBox, QSlider, QListWidget,
                                QCheckBox, QVBoxLayout, QHBoxLayout, QGroupBox)
from PySide6.QtCore import Qt
from PySide6.QtGui import QPainter, QColor, QFont

from ..state import NOTE_NAMES, SCALES, PALETTE, preset_name, BeatInstrument

_MISSING = object()   # sentinel: a section has never been rendered


class TrackPanel(QFrame):
    """Right panel with track settings, SF2 info, placement settings, and beat kit."""

    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self.state = app.state
        # Minimum (not fixed) width: as a dock widget this keeps the panel from
        # collapsing yet lets the user widen it — important now that it shares a
        # tabbed dock with the wider Plugins panel.
        self.setMinimumWidth(290)
        # Dirty-check: the last-rendered signature of everything the inspector
        # displays. refresh() is a no-op when it is unchanged, so an unrelated
        # action (adding a note, playback, …) no longer tears down and rebuilds
        # the whole panel — the destroy-and-rebuild churn that caused flicker.
        self._last_sig = None
        self._built_once = False
        self._sec_sig = {}          # per-section last-rendered signatures
        # Placement section retained state: the currently-built structure and
        # the placement its widgets are bound to (handlers read _cur_pl live so
        # they survive a switch to a different placement without a rebuild).
        self._pl_structure = None
        self._cur_pl = None
        self._cur_beat_pl = None
        # Track Settings retained state (same pattern as the Placement section).
        self._trk_structure = None
        self._cur_trk = None
        self._cur_bt = None
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Scrollable container
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        
        self.inner = QWidget()
        self.inner_layout = QVBoxLayout(self.inner)
        self.inner_layout.setSpacing(4)
        
        # Sections with size policies to prevent unwanted expansion
        from PySide6.QtWidgets import QSizePolicy
        
        self.trk_frame = QGroupBox('Track Settings')
        self.trk_frame.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.inner_layout.addWidget(self.trk_frame)

        self.sf2_frame = QGroupBox('Soundfont')
        self.sf2_frame.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.inner_layout.addWidget(self.sf2_frame)

        self.pl_frame = QGroupBox('Placement')
        self.pl_frame.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.inner_layout.addWidget(self.pl_frame)

        self.kit_frame = QGroupBox('Beat Kit')
        self.kit_frame.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.inner_layout.addWidget(self.kit_frame)

        self.auto_frame = QGroupBox('Automation Tracks')
        self.auto_frame.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.inner_layout.addWidget(self.auto_frame)

        # Node-params frame — shown only while a graph node is selected in the
        # signal-graph editor (context-aware inspector). Hidden otherwise.
        self.node_frame = QGroupBox('Node')
        self.node_frame.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.node_frame.hide()
        self.inner_layout.addWidget(self.node_frame)

        # The arrangement-side frames, grouped so we can show/hide them as a set
        # when toggling into node-params mode.
        self._arrange_frames = [self.trk_frame, self.sf2_frame, self.pl_frame,
                                self.kit_frame, self.auto_frame]

        self.inner_layout.addStretch()

        self.scroll_area.setWidget(self.inner)
        layout.addWidget(self.scroll_area)

    @staticmethod
    def _snap(obj):
        """A staleness-safe fingerprint of an object's fields — a superset of
        whatever the inspector might display from it, so any displayed change is
        caught (a few undisplayed fields cause the odd extra rebuild, which is
        harmless)."""
        if obj is None:
            return None
        try:
            return tuple(sorted((k, repr(v)) for k, v in vars(obj).items()))
        except Exception:
            return repr(obj)

    def _sf2_sig(self):
        """Soundfont identity — drives preset-name displays across sections."""
        sf2 = self.state.sf2
        if sf2 is None:
            return None
        name = getattr(sf2, 'name', None) or (
            sf2.get('name') if isinstance(sf2, dict) else None)
        presets = getattr(sf2, 'presets', None) or (
            sf2.get('presets') if isinstance(sf2, dict) else None)
        return (name, len(presets) if presets else 0)

    # -- Per-section signatures.  Each section rebuilds only when ITS signature
    #    changes, so e.g. adding a placement rebuilds the Placement section
    #    alone, not all five sections. --------------------------------------

    def _sig_node(self):
        node = getattr(self.app, 'sel_graph_node', None)
        if node is None:
            return None
        # Node-param controls use the canvas fast-path (no state.notify), so
        # only identity/type matters.
        return (getattr(node, 'node_id', None), getattr(node, 'node_type', None))

    def _sig_trk(self):
        s = self.state
        bt = s.find_beat_track(s.sel_beat_trk) if s.sel_beat_trk else None
        t = s.find_track(s.sel_trk) if s.sel_trk else None
        return (s.sel_beat_trk, self._snap(bt), s.sel_trk, self._snap(t),
                self._sf2_sig())

    def _sig_sf2(self):
        # The Soundfont section depends on the track only through its BANK (the
        # bank combo + filtered preset list); it is not otherwise per-track, so
        # keying on sel_trk would rebuild the heavy preset list on every track
        # switch even when the bank is identical.  Key on the bank instead.
        s = self.state
        t = s.find_track(s.sel_trk) if s.sel_trk else None
        return (self._sf2_sig(), getattr(t, 'bank', None))

    def _sig_pl(self):
        s = self.state
        bp = s.find_beat_placement(s.sel_beat_pl) if s.sel_beat_pl else None
        pl = s.find_placement(s.sel_pl) if s.sel_pl else None
        pl_extra = None
        if pl is not None:
            pat = s.placement_pattern(pl)
            pl_extra = (getattr(pat, 'key', None), getattr(pat, 'scale', None),
                        s.compute_transpose(pl))
        return (s.sel_beat_pl, self._snap(bp), s.sel_pl, self._snap(pl), pl_extra)

    def _sig_kit(self):
        s = self.state
        return (self._sf2_sig(), bool(s.sel_beat_trk),
                tuple((i.id, self._snap(i)) for i in s.beat_kit))

    def _sig_auto(self):
        s = self.state
        conn = {}
        if s.signal_graph is not None:
            for n in s.signal_graph.nodes:
                if n.node_type == 'control_source':
                    tid = n.params.get('automation_track_id')
                    if tid is not None:
                        conn[tid] = conn.get(tid, 0) + 1
        return tuple((a.id, self._snap(a), conn.get(a.id, 0))
                     for a in s.automation_tracks)

    def _inspector_sig(self):
        """Whole-inspector signature — the fast early-out: when it is unchanged,
        nothing the inspector shows changed and refresh() does nothing at all."""
        n = self._sig_node()
        if n is not None:
            return ('node', n)
        return ('arrange', self._sig_trk(), self._sig_sf2(), self._sig_pl(),
                self._sig_kit(), self._sig_auto())

    def refresh(self, force=False):
        """Refresh the inspector.  Two-level dirty-check: (1) if the whole-panel
        signature is unchanged, do nothing; (2) otherwise rebuild ONLY the
        sections whose own signature changed.  So an unrelated action skips
        entirely, and a genuine change (e.g. adding a placement) rebuilds just
        the one section that changed instead of tearing the whole panel down.

        When a graph node is selected in the signal-graph editor, the inspector
        switches to a node-params view; otherwise the arrangement-side sections.
        """
        try:
            sig = self._inspector_sig()
        except Exception:
            sig = object()   # unique → always rebuild on error
        if not force and self._built_once and sig == self._last_sig:
            return
        self._last_sig = sig
        self._built_once = True

        # Paints stay suppressed across whatever rebuilds, so the section
        # teardown/recreate paints once (see the earlier flicker fixes).
        self.setUpdatesEnabled(False)
        try:
            self._refresh_body(force)
            # Settle each rebuilt QGroupBox layout + the outer column
            # synchronously, so a deferred LayoutRequest can't repaint later.
            for frame in (self._arrange_frames + [self.node_frame]):
                fl = frame.layout()
                if fl is not None:
                    fl.activate()
            lay = self.inner.layout()
            if lay is not None:
                lay.activate()
        finally:
            self.setUpdatesEnabled(True)

    def _section(self, key, sig, render, force):
        """Rebuild section `key` via `render` only if its signature changed."""
        if force or self._sec_sig.get(key, _MISSING) != sig:
            self._sec_sig[key] = sig
            render()

    def _refresh_body(self, force=False):
        node = getattr(self.app, 'sel_graph_node', None)
        if node is not None:
            for f in self._arrange_frames:
                f.hide()
            self.node_frame.show()
            self._section('node', self._sig_node(),
                          lambda: self._render_node_params(node), force)
            return

        self.node_frame.hide()
        # Leaving node mode: the node section's cache no longer applies.
        self._sec_sig.pop('node', None)
        for f in self._arrange_frames:
            f.show()
        # Beat Kit and Soundfont are mutually exclusive by track type: a beat
        # track has a kit, an instrument track has a soundfont. Hide the
        # irrelevant one instead of showing an empty panel.
        is_beat = bool(self.state.sel_beat_trk)
        self.kit_frame.setVisible(is_beat)
        self.sf2_frame.setVisible(not is_beat)
        self._section('trk', self._sig_trk(), self._render_track_settings, force)
        self._section('sf2', self._sig_sf2(), self._render_sf2_info, force)
        self._section('pl', self._sig_pl(), self._render_placement_settings, force)
        self._section('kit', self._sig_kit(), self._render_beat_kit, force)
        self._section('auto', self._sig_auto(), self._render_automation_tracks, force)

    def _clear_frame(self, frame, keep_widget=None):
        if not frame.layout():
            # Create layout if it doesn't exist yet (first time)
            QVBoxLayout(frame)
        # Clear all items from the layout – widgets AND sub-layouts
        self._clear_layout(frame.layout())

    @staticmethod
    def _clear_layout(layout):
        """Recursively remove and destroy all items in a layout."""
        while layout.count():
            item = layout.takeAt(0)
            child_layout = item.layout()
            if child_layout:
                TrackPanel._clear_layout(child_layout)
            w = item.widget()
            if w:
                # Hide before deleteLater: the widget stays a child until the
                # event loop destroys it, and a still-visible unmanaged child
                # paints a ghost at its old geometry. Hiding removes it from
                # view (and from layout consideration) immediately.
                w.hide()
                w.deleteLater()

    def _render_track_settings(self):
        s = self.state
        bt = s.find_beat_track(s.sel_beat_trk) if s.sel_beat_trk else None
        t = None if bt else (s.find_track(s.sel_trk) if s.sel_trk else None)
        structure = 'beat' if bt else ('instrument' if t else 'none')

        # Retained-widget fast path (see the Placement section): while the
        # structure is unchanged, switching tracks updates the existing widgets
        # in place instead of destroying/recreating them — no section reflow.
        if structure == self._trk_structure:
            if structure == 'instrument':
                self._update_track_instrument(t)
            elif structure == 'beat':
                self._update_track_beat(bt)
            return

        self._trk_structure = structure
        self._clear_frame(self.trk_frame)
        layout = self.trk_frame.layout()
        if structure == 'beat':
            self._build_track_beat(layout, bt)
        elif structure == 'none':
            label = QLabel('Select a track')
            label.setStyleSheet('color: #888;')
            layout.addWidget(label)
        else:
            self._build_track_instrument(layout, t)

    # -- Track Settings: build once, then update in place --------------------

    def _build_track_instrument(self, layout, t):
        self._cur_trk = t
        name_row = QHBoxLayout()
        lbl = QLabel('Name'); lbl.setFont(QFont('TkDefaultFont', 7))
        lbl.setMinimumWidth(40); name_row.addWidget(lbl)
        self._trk_name = QLineEdit()
        self._trk_name.setFont(QFont('TkDefaultFont', 7))
        self._trk_name.editingFinished.connect(
            lambda: self._update_track(self._cur_trk, 'name', self._trk_name.text())
            if self._cur_trk else None)
        name_row.addWidget(self._trk_name)
        layout.addLayout(name_row)

        ch_layout = QHBoxLayout()
        ch_layout.addWidget(QLabel('Channel'))
        self._trk_ch = QComboBox()
        self._trk_ch.addItems([f'Ch {i+1}' + (' (Drums)' if i == 9 else '')
                               for i in range(16)])
        self._trk_ch.currentIndexChanged.connect(
            lambda idx: self._update_track(self._cur_trk, 'channel', idx)
            if self._cur_trk else None)
        ch_layout.addWidget(self._trk_ch)
        layout.addLayout(ch_layout)

        self._trk_preset = QLabel('')
        self._trk_preset.setStyleSheet('color: #e94560;')
        self._trk_preset.setFont(QFont('TkDefaultFont', 8))
        layout.addWidget(self._trk_preset)

        vol_layout = QHBoxLayout()
        vol_layout.addWidget(QLabel('Volume'))
        self._trk_vol = QSlider(Qt.Horizontal)
        self._trk_vol.setRange(0, 127)
        self._trk_vol.valueChanged.connect(
            lambda v: self._update_track(self._cur_trk, 'volume', v)
            if self._cur_trk else None)
        vol_layout.addWidget(self._trk_vol)
        self._trk_vol_lbl = QLabel('')
        self._trk_vol.valueChanged.connect(
            lambda v: self._trk_vol_lbl.setText(str(v)))
        vol_layout.addWidget(self._trk_vol_lbl)
        layout.addLayout(vol_layout)

        del_btn = QPushButton('Delete Track')
        del_btn.clicked.connect(
            lambda: self.app.delete_track(self._cur_trk.id) if self._cur_trk else None)
        layout.addWidget(del_btn)
        self._update_track_instrument(t)

    def _update_track_instrument(self, t):
        self._cur_trk = t
        s = self.state
        self._trk_name.setText(t.name)
        presets = None
        if s.sf2 and hasattr(s.sf2, 'presets'):
            presets = s.sf2.presets
        elif s.sf2 and isinstance(s.sf2, dict):
            presets = s.sf2.get('presets')
        self._trk_preset.setText(f'Preset: {preset_name(t.bank, t.program, presets)}')
        for w in (self._trk_ch, self._trk_vol):
            w.blockSignals(True)
        self._trk_ch.setCurrentIndex(t.channel)
        self._trk_vol.setValue(int(t.volume))
        for w in (self._trk_ch, self._trk_vol):
            w.blockSignals(False)
        self._trk_vol_lbl.setText(str(int(t.volume)))

    def _build_track_beat(self, layout, bt):
        self._cur_bt = bt
        name_row = QHBoxLayout()
        lbl = QLabel('Name'); lbl.setFont(QFont('TkDefaultFont', 7))
        lbl.setMinimumWidth(40); name_row.addWidget(lbl)
        self._bt_name = QLineEdit()
        self._bt_name.setFont(QFont('TkDefaultFont', 7))
        self._bt_name.editingFinished.connect(
            lambda: self._update_beat_track(self._cur_bt, 'name', self._bt_name.text())
            if self._cur_bt else None)
        name_row.addWidget(self._bt_name)
        layout.addLayout(name_row)
        label = QLabel('Beat Track')
        label.setStyleSheet('color: #e94560;')
        label.setFont(QFont('TkDefaultFont', 9))
        layout.addWidget(label)
        del_btn = QPushButton('Delete Track')
        del_btn.clicked.connect(
            lambda: self.app.delete_beat_track(self._cur_bt.id) if self._cur_bt else None)
        layout.addWidget(del_btn)
        self._update_track_beat(bt)

    def _update_track_beat(self, bt):
        self._cur_bt = bt
        self._bt_name.setText(bt.name)

    def _render_sf2_info(self):
        self._clear_frame(self.sf2_frame)
        layout = self.sf2_frame.layout()
        s = self.state

        if not s.sf2:
            label = QLabel('No soundfont loaded')
            label.setStyleSheet('color: #888;')
            layout.addWidget(label)
            return

        sf2_name = s.sf2.name if hasattr(s.sf2, 'name') else (
            s.sf2.get('name', 'Unknown') if isinstance(s.sf2, dict) else 'Unknown')
        name_label = QLabel(sf2_name)
        name_label.setFont(QFont('TkDefaultFont', 8))
        name_label.setWordWrap(True)
        layout.addWidget(name_label)

        presets = s.sf2.presets if hasattr(s.sf2, 'presets') else (
            s.sf2.get('presets', []) if isinstance(s.sf2, dict) else [])
        if not presets:
            return

        # Bank filter
        t = s.find_track(s.sel_trk)
        current_bank = t.bank if t else 0
        banks = sorted(set(p['bank'] for p in presets))

        bank_layout = QHBoxLayout()
        bank_layout.addWidget(QLabel('Bank'))
        bank_cb = QComboBox()
        bank_cb.addItems([f'Bank {b}' for b in banks])
        try:
            bank_cb.setCurrentIndex(banks.index(current_bank))
        except ValueError:
            if banks:
                bank_cb.setCurrentIndex(0)
        bank_cb.currentIndexChanged.connect(
            lambda idx: self._on_bank_change(banks[idx]))
        bank_layout.addWidget(bank_cb)
        layout.addLayout(bank_layout)

        # Preset list - reduced max height to prevent expansion
        filtered = [p for p in presets if p['bank'] == current_bank]
        # Sort by program number
        filtered.sort(key=lambda p: p['program'])
        self.preset_listbox = QListWidget()
        self.preset_listbox.setMaximumHeight(120)
        self.preset_listbox.setMinimumHeight(80)
        for p in filtered:
            self.preset_listbox.addItem(f"{p['program']:3d}  {p['name']}")
        # Single click to select
        self.preset_listbox.itemClicked.connect(
            lambda: self._on_preset_select(filtered))
        # Double-click also works
        self.preset_listbox.itemDoubleClicked.connect(
            lambda: self._on_preset_select(filtered))
        layout.addWidget(self.preset_listbox)

    def _render_placement_settings(self):
        s = self.state
        bp = s.find_beat_placement(s.sel_beat_pl) if s.sel_beat_pl else None
        pl = None if bp else (s.find_placement(s.sel_pl) if s.sel_pl else None)
        structure = 'beat' if bp else ('melodic' if pl else 'none')

        # Retained-widget fast path: when the STRUCTURE is unchanged (e.g. one
        # melodic placement selected, then another) update the existing widgets'
        # values in place instead of destroying and recreating them.  This is
        # what stops the section from collapsing+refilling — the reflow that
        # visibly reorders the panel on every placement change.
        if structure == self._pl_structure:
            if structure == 'melodic':
                self._update_placement_melodic(pl)
            elif structure == 'beat':
                self._update_placement_beat(bp)
            return

        self._pl_structure = structure
        self._clear_frame(self.pl_frame)
        layout = self.pl_frame.layout()
        if structure == 'beat':
            self._build_placement_beat(layout, bp)
        elif structure == 'none':
            label = QLabel('Select a placement')
            label.setStyleSheet('color: #888;')
            layout.addWidget(label)
        else:
            self._build_placement_melodic(layout, pl)

    # -- Placement section: build once, then update in place -----------------

    def _build_placement_melodic(self, layout, pl):
        self._cur_pl = pl
        key_layout = QHBoxLayout()
        key_layout.addWidget(QLabel('To Key'))
        self._pl_key_cb = QComboBox()
        self._pl_key_cb.addItems(['(none)'] + NOTE_NAMES[:12])
        self._pl_key_cb.currentIndexChanged.connect(self._on_pl_key_change)
        key_layout.addWidget(self._pl_key_cb)
        # Which way the key change goes (C -> B: up 11, down 1, nearest = down 1)
        self._pl_keydir_cb = QComboBox()
        for label, val in (('up', 'up'), ('down', 'down'), ('nearest', 'nearest')):
            self._pl_keydir_cb.addItem(label, val)
        self._pl_keydir_cb.setToolTip(
            'Direction of the key change: up (0..+11), down (-11..0), '
            'or nearest (-5..+6 semitones)')
        self._pl_keydir_cb.currentIndexChanged.connect(
            lambda i: self._update_pl(self._cur_pl, 'key_dir',
                                      self._pl_keydir_cb.itemData(i))
            if self._cur_pl else None)
        key_layout.addWidget(self._pl_keydir_cb)
        layout.addLayout(key_layout)

        deg_row = QHBoxLayout()
        deg_row.addWidget(QLabel('Scale steps'))
        self._pl_degree_spin = QSpinBox()
        self._pl_degree_spin.setRange(-21, 21)
        self._pl_degree_spin.setToolTip(
            "Shift by steps of the pattern's scale (+2 = a third up within "
            "the key, -2 = a third down). Out-of-scale notes keep their "
            "chromatic offset.")
        self._pl_degree_spin.valueChanged.connect(
            lambda v: self._update_pl(self._cur_pl, 'degree_shift', int(v))
            if self._cur_pl else None)
        deg_row.addWidget(self._pl_degree_spin)
        layout.addLayout(deg_row)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel('Mode'))
        self._pl_mode_cb = QComboBox()
        self._pl_mode_cb.addItem('(pattern)', None)
        for name in SCALES:
            self._pl_mode_cb.addItem(name, name)
        self._pl_mode_cb.setToolTip(
            "Remap the pattern's scale degrees onto this scale (same root), "
            "e.g. major -> minor. Different-size scales snap to the nearest "
            "scale tone.")
        self._pl_mode_cb.currentIndexChanged.connect(
            lambda i: self._update_pl(self._cur_pl, 'target_scale',
                                      self._pl_mode_cb.itemData(i))
            if self._cur_pl else None)
        mode_row.addWidget(self._pl_mode_cb)
        layout.addLayout(mode_row)

        shift_row = QHBoxLayout()
        shift_row.addWidget(QLabel('Shift'))
        self._pl_shift_spin = QSpinBox()
        self._pl_shift_spin.setRange(-48, 48)
        self._pl_shift_spin.valueChanged.connect(
            lambda v: self._update_pl(self._cur_pl, 'transpose', int(v))
            if self._cur_pl else None)
        shift_row.addWidget(self._pl_shift_spin)
        layout.addLayout(shift_row)

        self._pl_info_lbl = QLabel('')
        self._pl_info_lbl.setStyleSheet('color: #888;')
        self._pl_info_lbl.setFont(QFont('TkDefaultFont', 7))
        layout.addWidget(self._pl_info_lbl)

        rep_row = QHBoxLayout()
        rep_row.addWidget(QLabel('Repeats'))
        self._pl_repeats_spin = QSpinBox()
        self._pl_repeats_spin.setRange(1, 128)
        self._pl_repeats_spin.valueChanged.connect(
            lambda v: self._update_pl(self._cur_pl, 'repeats', int(v))
            if self._cur_pl else None)
        rep_row.addWidget(self._pl_repeats_spin)
        layout.addLayout(rep_row)

        del_btn = QPushButton('Remove')
        del_btn.clicked.connect(
            lambda: self._del_pl(self._cur_pl.id) if self._cur_pl else None)
        layout.addWidget(del_btn)
        self._update_placement_melodic(pl)

    def _update_placement_melodic(self, pl):
        self._cur_pl = pl
        s = self.state
        for w in (self._pl_key_cb, self._pl_shift_spin, self._pl_repeats_spin,
                  self._pl_keydir_cb, self._pl_degree_spin, self._pl_mode_cb):
            w.blockSignals(True)
        if pl.target_key:
            try:
                self._pl_key_cb.setCurrentText(pl.target_key)
            except Exception:
                self._pl_key_cb.setCurrentIndex(0)
        else:
            self._pl_key_cb.setCurrentIndex(0)
        self._pl_shift_spin.setValue(int(pl.transpose))
        self._pl_repeats_spin.setValue(int(pl.repeats))
        self._pl_keydir_cb.setCurrentIndex(
            max(0, self._pl_keydir_cb.findData(pl.key_dir or 'up')))
        self._pl_degree_spin.setValue(int(pl.degree_shift or 0))
        self._pl_mode_cb.setCurrentIndex(
            max(0, self._pl_mode_cb.findData(pl.target_scale)))
        for w in (self._pl_key_cb, self._pl_shift_spin, self._pl_repeats_spin,
                  self._pl_keydir_cb, self._pl_degree_spin, self._pl_mode_cb):
            w.blockSignals(False)
        pat = s.placement_pattern(pl)
        ts = s.compute_transpose(pl)
        pk = pat.key if pat else 'C'
        ps = pat.scale if pat else 'major'
        info = f'Base: {pk} {ps} -> {ts:+d} semi'
        if pl.degree_shift:
            info += f', {pl.degree_shift:+d} steps'
        if pl.target_scale and pl.target_scale != ps:
            info += f', as {pl.target_scale}'
        self._pl_info_lbl.setText(info)

    def _on_pl_key_change(self, idx):
        pl = self._cur_pl
        if pl is None:
            return
        pl.target_key = None if idx == 0 else self._pl_key_cb.currentText()
        self.state.notify('placement_settings')

    def _build_placement_beat(self, layout, bp):
        self._cur_beat_pl = bp
        label = QLabel('Beat Placement')
        label.setStyleSheet('color: #e94560;')
        label.setFont(QFont('TkDefaultFont', 8))
        layout.addWidget(label)
        rep_row = QHBoxLayout()
        rep_row.addWidget(QLabel('Repeats'))
        self._pl_beat_repeats = QSpinBox()
        self._pl_beat_repeats.setRange(1, 128)
        self._pl_beat_repeats.valueChanged.connect(
            lambda v: self._update_beat_pl(self._cur_beat_pl, 'repeats', int(v))
            if self._cur_beat_pl else None)
        rep_row.addWidget(self._pl_beat_repeats)
        layout.addLayout(rep_row)
        del_btn = QPushButton('Remove')
        del_btn.clicked.connect(
            lambda: self._del_beat_pl(self._cur_beat_pl.id) if self._cur_beat_pl else None)
        layout.addWidget(del_btn)
        self._update_placement_beat(bp)

    def _update_placement_beat(self, bp):
        self._cur_beat_pl = bp
        self._pl_beat_repeats.blockSignals(True)
        self._pl_beat_repeats.setValue(int(bp.repeats))
        self._pl_beat_repeats.blockSignals(False)

    def _render_beat_kit(self):
        self._clear_frame(self.kit_frame)
        layout = self.kit_frame.layout()

        if not self.state.beat_kit:
            label = QLabel('No instruments. Click + to add.')
            label.setStyleSheet('color: #888;')
            label.setFont(QFont('TkDefaultFont', 8))
            layout.addWidget(label)
        else:
            for i, inst in enumerate(self.state.beat_kit):
                color = PALETTE[i % len(PALETTE)]
                inst_widget = self._create_inst_widget(inst, color)
                layout.addWidget(inst_widget)

        add_btn = QPushButton('+ Instrument')
        add_btn.clicked.connect(self.app.add_beat_instrument)
        layout.addWidget(add_btn)

    def _create_inst_widget(self, inst, color):
        widget = QFrame()
        widget_layout = QVBoxLayout(widget)
        widget_layout.setContentsMargins(4, 4, 4, 4)
        widget_layout.setSpacing(0)

        # Header row (clickable to expand/collapse)
        hdr_frame = QFrame()
        hdr_frame.setCursor(Qt.PointingHandCursor)
        hdr_layout = QHBoxLayout(hdr_frame)
        hdr_layout.setContentsMargins(0, 0, 0, 4)
        
        # Color indicator
        color_widget = ColorDot(color)
        hdr_layout.addWidget(color_widget)
        
        name_label = QLabel(inst.name)
        name_label.setFont(QFont('TkDefaultFont', 8, QFont.Bold))
        hdr_layout.addWidget(name_label, 1)

        play_btn = QPushButton('▶')
        play_btn.setMaximumWidth(30)
        play_btn.clicked.connect(lambda: self.app.play_beat_hit(inst.id))
        hdr_layout.addWidget(play_btn)

        del_btn = QPushButton('✕')
        del_btn.setMaximumWidth(30)
        del_btn.clicked.connect(lambda: self.app.delete_beat_instrument(inst.id))
        hdr_layout.addWidget(del_btn)

        widget_layout.addWidget(hdr_frame)

        # Detail rows (collapsible)
        det_frame = QFrame()
        det_layout = QVBoxLayout(det_frame)
        det_layout.setContentsMargins(12, 0, 0, 0)

        # Name
        self._small_row(det_layout, 'Name', inst.name,
                        lambda v, inst=inst: self._update_inst(inst, 'name', v))

        # Channel
        ch_layout = QHBoxLayout()
        ch_label = QLabel('Ch')
        ch_label.setMinimumWidth(40)
        ch_label.setFont(QFont('TkDefaultFont', 7))
        ch_layout.addWidget(ch_label)
        
        ch_cb = QComboBox()
        ch_cb.addItems([f'Ch {i+1}' + (' (Drums)' if i == 9 else '')
                        for i in range(16)])
        ch_cb.setCurrentIndex(inst.channel)
        ch_cb.currentIndexChanged.connect(
            lambda idx, inst=inst: self._update_inst(inst, 'channel', idx))
        ch_layout.addWidget(ch_cb)
        det_layout.addLayout(ch_layout)

        # For drum channel (9/Ch 10), only show pitch
        # For other channels, show bank and program dropdowns
        if inst.channel == 9:  # Drum channel
            # Pitch
            pitch_layout = QHBoxLayout()
            pitch_label = QLabel('Pitch')
            pitch_label.setMinimumWidth(40)
            pitch_label.setFont(QFont('TkDefaultFont', 7))
            pitch_layout.addWidget(pitch_label)
            
            pitch_spin = QSpinBox()
            pitch_spin.setRange(0, 127)
            pitch_spin.setValue(inst.pitch)
            pitch_spin.valueChanged.connect(
                lambda v, inst=inst: self._update_inst(inst, 'pitch', v))
            pitch_layout.addWidget(pitch_spin)
            
            nn = NOTE_NAMES[inst.pitch % 12]
            octave = inst.pitch // 12 - 1
            pitch_note = QLabel(f'{nn}{octave}')
            pitch_note.setStyleSheet('color: #888;')
            pitch_note.setFont(QFont('TkDefaultFont', 7))
            pitch_layout.addWidget(pitch_note)
            det_layout.addLayout(pitch_layout)
        else:
            # Get presets from soundfont if available
            presets = None
            if self.state.sf2 and hasattr(self.state.sf2, 'presets'):
                presets = self.state.sf2.presets
            elif self.state.sf2 and isinstance(self.state.sf2, dict):
                presets = self.state.sf2.get('presets')

            if presets:
                # Bank dropdown
                banks = sorted(set(p['bank'] for p in presets))
                bank_layout = QHBoxLayout()
                bank_label = QLabel('Bank')
                bank_label.setMinimumWidth(40)
                bank_label.setFont(QFont('TkDefaultFont', 7))
                bank_layout.addWidget(bank_label)
                
                bank_cb = QComboBox()
                bank_cb.addItems([f'{b}' for b in banks])
                try:
                    bank_cb.setCurrentIndex(banks.index(inst.bank))
                except ValueError:
                    if banks:
                        bank_cb.setCurrentIndex(0)
                bank_cb.currentIndexChanged.connect(
                    lambda idx, inst=inst, banks=banks: self._update_inst_bank_and_refresh(inst, banks[idx]))
                bank_layout.addWidget(bank_cb)
                det_layout.addLayout(bank_layout)

                # Program dropdown with names
                current_bank = inst.bank
                filtered = [p for p in presets if p['bank'] == current_bank]
                filtered.sort(key=lambda p: p['program'])
                
                prog_layout = QHBoxLayout()
                prog_label = QLabel('Prog')
                prog_label.setMinimumWidth(40)
                prog_label.setFont(QFont('TkDefaultFont', 7))
                prog_layout.addWidget(prog_label)
                
                prog_cb = QComboBox()
                prog_cb.setMaximumHeight(200)
                for p in filtered:
                    prog_cb.addItem(f"{p['program']:3d} {p['name']}", p['program'])
                # Find current program
                try:
                    current_idx = next(i for i, p in enumerate(filtered) if p['program'] == inst.program)
                    prog_cb.setCurrentIndex(current_idx)
                except StopIteration:
                    pass
                prog_cb.currentIndexChanged.connect(
                    lambda idx, inst=inst, filtered=filtered: 
                        self._update_inst(inst, 'program', filtered[idx]['program']) if idx < len(filtered) else None)
                prog_layout.addWidget(prog_cb)
                det_layout.addLayout(prog_layout)
            else:
                # No soundfont - show numeric spinners
                bank_layout = QHBoxLayout()
                bank_label = QLabel('Bank')
                bank_label.setMinimumWidth(40)
                bank_label.setFont(QFont('TkDefaultFont', 7))
                bank_layout.addWidget(bank_label)
                
                bank_spin = QSpinBox()
                bank_spin.setRange(0, 16383)
                bank_spin.setValue(inst.bank)
                bank_spin.valueChanged.connect(
                    lambda v, inst=inst: self._update_inst(inst, 'bank', v))
                bank_layout.addWidget(bank_spin)
                det_layout.addLayout(bank_layout)

                prog_layout = QHBoxLayout()
                prog_label = QLabel('Prog')
                prog_label.setMinimumWidth(40)
                prog_label.setFont(QFont('TkDefaultFont', 7))
                prog_layout.addWidget(prog_label)
                
                prog_spin = QSpinBox()
                prog_spin.setRange(0, 127)
                prog_spin.setValue(inst.program)
                prog_spin.valueChanged.connect(
                    lambda v, inst=inst: self._update_inst(inst, 'program', v))
                prog_layout.addWidget(prog_spin)
                det_layout.addLayout(prog_layout)

            # Pitch (still shown for non-drum channels)
            pitch_layout = QHBoxLayout()
            pitch_label = QLabel('Pitch')
            pitch_label.setMinimumWidth(40)
            pitch_label.setFont(QFont('TkDefaultFont', 7))
            pitch_layout.addWidget(pitch_label)
            
            pitch_spin = QSpinBox()
            pitch_spin.setRange(0, 127)
            pitch_spin.setValue(inst.pitch)
            pitch_spin.valueChanged.connect(
                lambda v, inst=inst: self._update_inst(inst, 'pitch', v))
            pitch_layout.addWidget(pitch_spin)
            
            nn = NOTE_NAMES[inst.pitch % 12]
            octave = inst.pitch // 12 - 1
            pitch_note = QLabel(f'{nn}{octave}')
            pitch_note.setStyleSheet('color: #888;')
            pitch_note.setFont(QFont('TkDefaultFont', 7))
            pitch_layout.addWidget(pitch_note)
            det_layout.addLayout(pitch_layout)

        # Velocity
        vel_layout = QHBoxLayout()
        vel_label = QLabel('Vel')
        vel_label.setMinimumWidth(40)
        vel_label.setFont(QFont('TkDefaultFont', 7))
        vel_layout.addWidget(vel_label)
        
        vel_slider = QSlider(Qt.Horizontal)
        vel_slider.setRange(1, 127)
        vel_slider.setValue(inst.velocity)
        vel_slider.valueChanged.connect(
            lambda v, inst=inst: self._update_inst(inst, 'velocity', v))
        vel_layout.addWidget(vel_slider)
        
        vel_num = QLabel(str(inst.velocity))
        vel_slider.valueChanged.connect(lambda v: vel_num.setText(str(v)))
        vel_layout.addWidget(vel_num)
        det_layout.addLayout(vel_layout)

        # Split routing
        route_cb = QCheckBox('Route separately')
        route_cb.setFont(QFont('TkDefaultFont', 7))
        route_cb.setChecked(inst.split_routing)
        route_cb.toggled.connect(
            lambda v, inst=inst: self._toggle_split_routing(inst, v))
        det_layout.addWidget(route_cb)

        widget_layout.addWidget(det_frame)
        
        # Store collapsed state on widget itself
        if not hasattr(inst, '_ui_collapsed'):
            inst._ui_collapsed = False
        det_frame.setVisible(not inst._ui_collapsed)
        
        # Click handler for header to toggle collapse
        def toggle_collapse(event):
            inst._ui_collapsed = not inst._ui_collapsed
            det_frame.setVisible(not inst._ui_collapsed)
        
        hdr_frame.mousePressEvent = toggle_collapse
        
        return widget

    # Helpers
    def _render_node_params(self, node):
        """Render the selected graph node's params + port-exposure toggles.

        Reuses the graph canvas's settings-widget builder so edits route through
        the same low-latency param_changed → set_param path (no graph rebuild).
        """
        self._clear_frame(self.node_frame)
        layout = self.node_frame.layout()
        layout.setContentsMargins(6, 4, 4, 4)  # tight — reclaim left padding
        self.node_frame.setTitle(node.display_name or node.node_type)

        canvas = getattr(self.app, '_sel_graph_canvas', None)
        if canvas is None:
            layout.addWidget(QLabel('Graph editor not available'))
            return
        try:
            from ..graph_editor.node_canvas import _make_default_settings_widget
            from ..graph_editor.graph_model import PortType
        except Exception:
            layout.addWidget(QLabel('Graph editor not available'))
            return

        w = _make_default_settings_widget(
            node, self.node_frame, canvas._on_node_param_changed,
            settings=getattr(canvas, '_settings', None),
            force_single_col=True,
            state=getattr(canvas, '_state', None),
            canvas=canvas)
        if w is not None:
            # Dim controls whose ports are wired (driven by an upstream signal).
            if hasattr(w, 'refresh_wired_ports'):
                wired = {c.to_port for c in canvas.model.connections
                         if c.to_node == node.node_id}
                try:
                    w.refresh_wired_ports(wired)
                except Exception:
                    pass
            layout.addWidget(w)
        else:
            lbl = QLabel('This node has no editable parameters.')
            lbl.setStyleSheet('color: #888;')
            layout.addWidget(lbl)

        # Promote-to-port: expose a control param as a wireable input port.
        ctrl_inputs = [p for p in node.input_ports()
                       if p.ptype == PortType.CONTROL]
        if ctrl_inputs:
            hdr = QLabel('Expose as port')
            hdr.setStyleSheet('color: #7a88a8; font-size: 8px;')
            layout.addWidget(hdr)
            for p in ctrl_inputs:
                cb = QCheckBox(p.name)
                cb.setChecked(p.port_id not in node.hidden_ports)
                cb.setToolTip(
                    'Show an input port on the node so automation or a control '
                    'signal can be wired into this parameter.')
                cb.toggled.connect(
                    lambda checked, port=p: self._toggle_node_port(port, checked))
                layout.addWidget(cb)

    def _toggle_node_port(self, port, exposed):
        node = getattr(self.app, 'sel_graph_node', None)
        canvas = getattr(self.app, '_sel_graph_canvas', None)
        if node is None or canvas is None:
            return
        if exposed:
            canvas._reveal_port(node, port)
        else:
            canvas._hide_port(node, port)
        # Re-render so wired-dimming reflects any removed connections.
        self._render_node_params(node)

    def _row(self, layout, label, value, on_change):
        row = QHBoxLayout()
        row.addWidget(QLabel(label))
        entry = QLineEdit(value)
        entry.editingFinished.connect(lambda: on_change(entry.text()))
        row.addWidget(entry)
        layout.addLayout(row)

    def _small_row(self, layout, label, value, on_change):
        row = QHBoxLayout()
        lbl = QLabel(label)
        lbl.setFont(QFont('TkDefaultFont', 7))
        lbl.setMinimumWidth(40)
        row.addWidget(lbl)
        entry = QLineEdit(value)
        entry.setFont(QFont('TkDefaultFont', 7))
        entry.editingFinished.connect(lambda: on_change(entry.text()))
        row.addWidget(entry)
        layout.addLayout(row)

    def _num_row(self, layout, label, value, min_val, max_val, on_change,
                 step=1, is_float=False):
        row = QHBoxLayout()
        row.addWidget(QLabel(label))
        spin = QSpinBox()
        spin.setRange(min_val, max_val)
        spin.setSingleStep(step)
        spin.setValue(int(value))
        spin.valueChanged.connect(lambda v: on_change(int(v)))
        row.addWidget(spin)
        layout.addLayout(row)

    def _update_track(self, track, key, value):
        setattr(track, key, value)
        self.state.notify('track_settings')

    def _update_beat_track(self, bt, key, value):
        setattr(bt, key, value)
        self.state.notify('beat_track_settings')

    def _update_pl(self, pl, key, value):
        setattr(pl, key, value)
        self.state.notify('placement_settings')

    def _update_beat_pl(self, bp, key, value):
        setattr(bp, key, value)
        self.state.notify('beat_placement_settings')

    def _update_inst(self, inst, key, value):
        setattr(inst, key, value)
        self.state.notify('beat_kit')

    def _toggle_split_routing(self, inst, value):
        inst.split_routing = value
        self.state.notify('beat_kit')
        if hasattr(self.app, 'engine') and self.app.engine:
            self.app.engine.mark_dirty()

    def _update_inst_bank_and_refresh(self, inst, bank):
        """Update bank and refresh to reload program dropdown."""
        inst.bank = bank
        self.state.notify('beat_kit')

    def _del_pl(self, plid):
        self.state.placements = [p for p in self.state.placements if p.id != plid]
        self.state.sel_pl = None
        self.state.notify('del_pl')

    def _del_beat_pl(self, bplid):
        self.state.beat_placements = [p for p in self.state.beat_placements if p.id != bplid]
        self.state.sel_beat_pl = None
        self.state.notify('del_beat_pl')

    def _on_bank_change(self, bank):
        t = self.state.find_track(self.state.sel_trk)
        if t:
            t.bank = bank
            self.state.notify('track_settings')

    def _on_preset_select(self, filtered_presets):
        idx = self.preset_listbox.currentRow()
        if idx >= 0 and idx < len(filtered_presets):
            p = filtered_presets[idx]
            t = self.state.find_track(self.state.sel_trk)
            if t:
                t.bank = p['bank']
                t.program = p['program']
                # Notify state change so other components update
                self.state.notify('track_settings')
                # Refresh track settings section
                self._render_track_settings()

    def _render_automation_tracks(self):
        """Render automation tracks section."""
        self._clear_frame(self.auto_frame)
        layout = self.auto_frame.layout()
        
        # List of tracks (no add button here - it's in the topbar)
        if not self.state.automation_tracks:
            lbl = QLabel('No automation tracks\n(Use + Auto Track button in toolbar)')
            lbl.setStyleSheet('color: #666; font-size: 9px;')
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setWordWrap(True)
            layout.addWidget(lbl)
        else:
            for track in self.state.automation_tracks:
                item_frame = QFrame()
                item_frame.setFrameStyle(QFrame.Box)
                item_frame.setStyleSheet('border: 1px solid #2a2a4a; padding: 4px;')
                item_layout = QVBoxLayout(item_frame)
                item_layout.setContentsMargins(4, 4, 4, 4)
                item_layout.setSpacing(2)
                
                # Track name
                name_lbl = QLabel(track.name)
                name_lbl.setStyleSheet('color: #eee; font-weight: bold;')
                item_layout.addWidget(name_lbl)
                
                # Info about connected control sources
                # Count how many control source nodes reference this track
                connected_count = 0
                if self.state.signal_graph:
                    for node in self.state.signal_graph.nodes:
                        if node.node_type == 'control_source':
                            if node.params.get('automation_track_id') == track.id:
                                connected_count += 1
                
                if connected_count > 0:
                    info_text = f'Connected to {connected_count} Control Source node{"s" if connected_count != 1 else ""}'
                    info_color = '#4a90e2'
                else:
                    info_text = 'Not connected (create Control Source node in graph editor)'
                    info_color = '#888'
                
                info_lbl = QLabel(info_text)
                info_lbl.setStyleSheet(f'color: {info_color}; font-size: 9px;')
                info_lbl.setWordWrap(True)
                item_layout.addWidget(info_lbl)
                
                # Buttons
                btn_layout = QHBoxLayout()
                btn_layout.setSpacing(2)
                
                edit_btn = QPushButton('Edit')
                edit_btn.setMaximumWidth(60)
                edit_btn.clicked.connect(lambda checked, tid=track.id: self._edit_automation_track(tid))
                btn_layout.addWidget(edit_btn)
                
                del_btn = QPushButton('Delete')
                del_btn.setMaximumWidth(60)
                del_btn.clicked.connect(lambda checked, tid=track.id: self._del_automation_track(tid))
                btn_layout.addWidget(del_btn)
                
                item_layout.addLayout(btn_layout)
                layout.addWidget(item_frame)

    def _edit_automation_track(self, track_id):
        """Open dialog to edit automation track."""
        track = self.state.find_automation_track(track_id)
        if not track:
            return
        from ..ui.automation_dialogs import AutomationTrackDialog
        dlg = AutomationTrackDialog(self, self.state, track=track)
        if dlg.exec():
            self.state.notify('automation_track_dialog')

    def _del_automation_track(self, track_id):
        """Delete automation track and its placements."""
        # Remove placements on this track
        self.state.automation_placements = [
            p for p in self.state.automation_placements if p.track_id != track_id
        ]
        # Remove track
        self.state.automation_tracks = [
            t for t in self.state.automation_tracks if t.id != track_id
        ]
        if self.state.sel_auto_trk == track_id:
            self.state.sel_auto_trk = None
        self.state.notify('automation_track_deleted')


class ColorDot(QWidget):
    """Small colored circle indicator."""

    def __init__(self, color, parent=None):
        super().__init__(parent)
        self.color = QColor(color)
        self.setFixedSize(10, 10)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(self.color)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(1, 1, 8, 8)
