"""Per-network process editor and an independent current-geometry highlight."""
from matplotlib.collections import PatchCollection, PolyCollection

from .network_rules import FIELDS
from .qt_compat import QtWidgets as W


class NetworkEditor:
    def __init__(self,window,layout):
        self.w=window
        self.toggle=W.QCheckBox('网络单独处理')
        layout.addWidget(self.toggle)
        self.combo=W.QComboBox();self.combo.setAccessibleName('网络')
        self.combo.setToolTip('空白行表示全局；-- 表示各网络的值不同。修改全局值会统一此项。')
        layout.addWidget(self.combo);self.combo.hide()
        self.baseline={};self.overrides={};self.names={};self.catalogue=None
        self.default_names={};self.by_key={};self.guards={}
        self.toggle.toggled.connect(self.changed_mode);self.combo.currentIndexChanged.connect(self.selected)

    def bind_field(self,key,spin,minimum):
        self.guards[key]=minimum
        self.baseline[key]=spin.value()
        spin.setMinimum(minimum-spin.singleStep())
        spin.setSpecialValueText('--')
        spin.valueChanged.connect(lambda value:self.edit(key,value))

    def restore(self,p,names):
        self.catalogue=None;self.default_names.clear();self.by_key.clear()
        self.overrides={k:dict(v) for k,v in p.network_rules.items()}
        self.names=dict(names)
        self.baseline={k:getattr(p,k) for k in FIELDS}
        blocked=self.toggle.blockSignals(True);self.toggle.setChecked(p.network_rules_enabled);self.toggle.blockSignals(blocked)
        self.populate()

    def install(self,connections):
        self.catalogue=connections.network_catalogue
        keys=self.catalogue.keys
        self.by_key={key:n for n,key in keys.items()}
        self.default_names=dict(self.catalogue.names)
        ambiguous,conflicting=getattr(self.catalogue,'label_warnings',(0,0))
        if ambiguous or conflicting:
            self.w.log_bus.emit(f'网络标签存在歧义：{ambiguous} 个落在多个网络，{conflicting} 个网络有多个名称。歧义网络保留自动命名。','WARNING')
        self.populate()

    def valid(self):
        c=self.catalogue
        return c is not None and c.connections.data is self.w.data and c.connections.roles==self.w.roles() and c.connections.order==self.w.ordered_layers()

    def name(self,key):
        return self.names.get(key,self.default_names[key])

    def populate(self):
        previous=self.combo.currentData()
        blocked=self.combo.blockSignals(True)
        self.combo.clear();self.combo.addItem('',None)
        if self.toggle.isChecked() and self.valid():
            for key in self.default_names:self.combo.addItem(self.name(key),key)
        self.combo.setCurrentIndex(max(0,self.combo.findData(previous)))
        self.combo.blockSignals(blocked)
        self.combo.setVisible(self.toggle.isChecked())
        self.combo.setEnabled(self.combo.count()>1)
        self.display()

    def display(self):
        enabled=self.toggle.isChecked()
        chosen=self.combo.currentData() if enabled and self.valid() else None
        scope='active' if chosen is not None else 'available' if enabled else ''
        for key,base in self.baseline.items():
            spin=self.w.fields.get(key)
            if spin is None:continue
            if spin.property('dsaNetworkScope')!=scope:
                spin.setProperty('dsaNetworkScope',scope)
                spin.style().unpolish(spin);spin.style().polish(spin);spin.update()
            value=self.overrides.get(chosen,{}).get(key,base)
            if chosen is None and self.toggle.isChecked() and self.valid():
                values={self.overrides.get(n,{}).get(key,base) for n in self.by_key}
                if values:value=next(iter(values)) if len(values)==1 else spin.minimum()
            blocked=spin.blockSignals(True);spin.setValue(value);spin.blockSignals(blocked)

    def edit(self,key,value):
        if self.w.loading:return
        if value<self.guards[key]:
            self.display();return
        selected=self.combo.currentData() if self.toggle.isChecked() and self.valid() else None
        if selected is None:
            self.baseline[key]=value
            for changes in self.overrides.values():changes.pop(key,None)
            self.overrides={k:v for k,v in self.overrides.items() if v}
        else:self.overrides.setdefault(selected,{})[key]=value
        self.w.invalidate()

    def parameters(self):
        return dict(self.baseline,network_rules_enabled=self.toggle.isChecked(),
                    network_rules={k:dict(v) for k,v in self.overrides.items()})

    def changed_mode(self,_):
        self.populate()
        if self.w.loading:return
        self.w.invalidate();self.w.plot_layout(preserve=True)

    def selected(self,_):
        self.display()
        if self.w.data is not None:self.w.plot_layout(preserve=True)

    def key_for(self,ref):
        if not self.toggle.isChecked() or not self.valid():return None
        network=self.catalogue.by_ref.get(ref)
        return self.catalogue.keys.get(network)

    def add_actions(self,menu,refs):
        keys=tuple(dict.fromkeys(key for ref in refs if (key:=self.key_for(ref)) is not None))
        if not keys:return
        menu.addAction('网络 · '+'、'.join(self.name(key) for key in keys)).setEnabled(False)
        if len(keys)==1 and not self.w.remote_locked:
            key=keys[0]
            menu.addAction('修改网络名',lambda:self.rename(key))
            menu.addAction('修改设计规则',lambda:self.edit_rules(key))

    def rename(self,key):
        if not self.valid() or key not in self.by_key:return
        value,ok=W.QInputDialog.getText(self.w,'修改网络名','网络名',text=self.name(key))
        if not ok:return
        value=value.strip()
        if not value or len(value)>120 or any(value.casefold()==self.name(other).casefold() for other in self.by_key if other!=key):
            self.w.error('网络名须为 1–120 个字符且不可重复');return
        self.names[key]=value
        index=self.combo.findData(key)
        if index>=0:self.combo.setItemText(index,value)
        else:self.populate()

    def edit_rules(self,key):
        if not self.valid():return
        self.w.controls.setCurrentIndex(self.w.process_index)
        self.combo.setCurrentIndex(self.combo.findData(key))
        for name in ('线宽线距','过孔包围量'):self.w.process_sections[name].setChecked(True)
        self.w.tabs.setCurrentIndex(0)

    def draw(self):
        w=self.w
        arrays=[];patches=[]
        key=self.combo.currentData()
        if key and self.toggle.isChecked() and self.valid():
            refs=set(self.catalogue.groups[self.by_key[key]])
            rendered=w.rendered_layers
            replacements=w.selection.replacements()
            hidden={(layer,i) for layer,rows in replacements.items() for q in rows for i in q['indices']}
            for layer,index in refs-hidden:
                if layer in rendered and index<len(rendered[layer]):arrays.append(rendered[layer][index])
            for layer,rows in replacements.items():
                if layer not in rendered:continue
                patches.extend(w.geometry_patch(q['geometry']) for q in rows if any((layer,i) in refs for i in q['indices']))
        if not hasattr(self,'raw_artist') or self.raw_artist.axes is not w.ax or self.raw_artist not in w.ax.collections:
            style=dict(facecolors=(1.,.54,.04,.17),edgecolors='#f28a05',linewidths=1.5,zorder=13.5)
            self.raw_artist=PolyCollection([],**style);self.actual_artist=PatchCollection([],**style)
            for artist in (self.raw_artist,self.actual_artist):w.ax.add_collection(artist,autolim=False)
        self.raw_artist.set_verts(arrays);self.actual_artist.set_paths(patches)
        self.raw_artist.set_visible(bool(arrays));self.actual_artist.set_visible(bool(patches))
