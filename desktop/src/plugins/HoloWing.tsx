import {useState} from 'react';
import {ArrowLeftRight, GripVertical, Plus, X} from 'lucide-react';
import {PanelInstance, PanelSize, PluginId, WingSide} from '../bridge';
import {CockpitContext, PLUGIN_MAP} from './registry';

const NEXT_SIZE: Record<PanelSize, PanelSize> = {s: 'm', m: 'l', l: 's'};

type Props = {
  side: WingSide;
  title: string;
  panels: PanelInstance[];
  ctx: CockpitContext;
  active: boolean;
  editMode: boolean;
  onFocusWing: () => void;
  onResize: (id: PluginId, size: PanelSize) => void;
  onMove: (dragId: PluginId, targetSide: WingSide, beforeId?: PluginId) => void;
  onSwapSide: (id: PluginId) => void;
  onRemove: (id: PluginId) => void;
  onOpenCatalog: (side: WingSide) => void;
};

export function HoloWing({
  side, title, panels, ctx, active, editMode,
  onFocusWing, onResize, onMove, onSwapSide, onRemove, onOpenCatalog,
}: Props) {
  const [dragOverId, setDragOverId] = useState<string | null>(null);
  const [wingDrop, setWingDrop] = useState(false);

  const readDragId = (e: React.DragEvent): PluginId | null => {
    const raw = e.dataTransfer.getData('text/esquadra-plugin') || e.dataTransfer.getData('text/plain');
    return raw && raw in PLUGIN_MAP ? (raw as PluginId) : null;
  };

  return (
    <aside
      className={`hud-wing wing-${side} ${active ? 'wing-active' : 'wing-peek'} ${editMode ? 'editing' : ''} ${wingDrop ? 'drop-ready' : ''}`}
      aria-label={title}
      onClick={() => { if (!active) onFocusWing(); }}
      onDragOver={editMode ? e => {
        e.preventDefault();
        e.dataTransfer.dropEffect = 'move';
        if (!wingDrop) setWingDrop(true);
      } : undefined}
      onDragLeave={editMode ? e => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
          setWingDrop(false);
          setDragOverId(null);
        }
      } : undefined}
      onDrop={editMode ? e => {
        e.preventDefault();
        setWingDrop(false);
        setDragOverId(null);
        const id = readDragId(e);
        if (id) onMove(id, side);
      } : undefined}
    >
      <div className="wing-banner">
        <span>{title}</span>
        {editMode && (
          <button
            type="button"
            className="wing-add-mini"
            onClick={e => { e.stopPropagation(); onOpenCatalog(side); }}
            title="Добавить HUD-панель в это крыло"
          >
            <Plus size={11}/> ПАНЕЛЬ
          </button>
        )}
      </div>

      {panels.length === 0 && editMode && (
        <div className="holo-plate empty-slot">
          <small>Перетащите сюда панель или добавьте из каталога.</small>
          <button type="button" className="hairline-btn" onClick={e => { e.stopPropagation(); onOpenCatalog(side); }}>
            <Plus size={12}/> Добавить панель
          </button>
        </div>
      )}

      {panels.map(item => {
        const spec = PLUGIN_MAP[item.id];
        if (!spec) return null;
        return (
          <section
            key={item.id}
            className={`holo-plate size-${item.size} ${editMode ? 'editable' : ''} ${dragOverId === item.id ? 'drag-over' : ''}`}
            data-plugin={item.id}
            data-size={item.size}
            draggable={editMode}
            onDragStart={editMode ? e => {
              e.dataTransfer.setData('text/esquadra-plugin', item.id);
              e.dataTransfer.setData('text/plain', item.id);
              e.dataTransfer.effectAllowed = 'move';
            } : undefined}
            onDragOver={editMode ? e => {
              e.preventDefault();
              e.stopPropagation();
              if (dragOverId !== item.id) setDragOverId(item.id);
            } : undefined}
            onDrop={editMode ? e => {
              e.preventDefault();
              e.stopPropagation();
              setDragOverId(null);
              setWingDrop(false);
              const dragId = readDragId(e);
              if (dragId && dragId !== item.id) onMove(dragId, side, item.id);
            } : undefined}
          >
            <div className="plate-bar">
              {editMode && (
                <span className="drag-grip" title="Перетащить панель"><GripVertical size={13}/></span>
              )}
              <h2><i>{spec.code}</i> {spec.title}</h2>
              {editMode && (
                <div className="plate-tools">
                  <button
                    type="button"
                    className="plate-btn size-pill"
                    title="Изменить размер панели (S / M / L)"
                    aria-label={`Размер ${spec.title}: ${item.size.toUpperCase()}`}
                    onClick={e => { e.stopPropagation(); onResize(item.id, NEXT_SIZE[item.size]); }}
                  >
                    {item.size.toUpperCase()}
                  </button>
                  <button
                    type="button"
                    className="plate-btn"
                    title={side === 'left' ? 'Перенести в правое крыло' : 'Перенести в левое крыло'}
                    aria-label={`Перенести ${spec.title}`}
                    onClick={e => { e.stopPropagation(); onSwapSide(item.id); }}
                  >
                    <ArrowLeftRight size={11}/>
                  </button>
                  <button
                    type="button"
                    className="plate-btn close"
                    title="Убрать панель из кокпита"
                    aria-label={`Убрать ${spec.title}`}
                    onClick={e => { e.stopPropagation(); onRemove(item.id); }}
                  >
                    <X size={11}/>
                  </button>
                </div>
              )}
            </div>
            <div className="plate-body">
              {spec.render(ctx, item.size)}
            </div>
          </section>
        );
      })}
    </aside>
  );
}
