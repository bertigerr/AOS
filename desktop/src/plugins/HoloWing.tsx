import {useState} from 'react';
import {ArrowLeftRight, GripVertical, Plus, X} from 'lucide-react';
import {GlassButton} from '@/components/liquid-glass';
import {PanelInstance, PanelSize, PluginId, WingSide} from '../bridge';
import {PLUGIN_MAP, PluginCtx} from './registry';

const SIZES: PanelSize[] = ['s', 'm', 'l'];

type Props = {
  side: WingSide;
  title: string;
  panels: PanelInstance[];
  active: boolean;
  editMode: boolean;
  ctx: PluginCtx;
  onFocus: () => void;
  onResize: (id: PluginId, size: PanelSize) => void;
  onMoveSide: (id: PluginId) => void;
  onRemove: (id: PluginId) => void;
  onReorder: (dragId: PluginId, targetSide: WingSide, beforeId?: PluginId) => void;
  onOpenCatalog: (side: WingSide) => void;
};

export function HoloWing({
  side,
  title,
  panels,
  active,
  editMode,
  ctx,
  onFocus,
  onResize,
  onMoveSide,
  onRemove,
  onReorder,
  onOpenCatalog,
}: Props) {
  const [dragOverId, setDragOverId] = useState<string | null>(null);

  return (
    <aside
      className={`wing wing-${side}${active ? ' wing-focus' : ''}${editMode ? ' wing-edit' : ''}${dragOverId === '__wing__' ? ' wing-drop' : ''}`}
      onClick={onFocus}
      onDragOver={e => {
        if (!editMode) return;
        e.preventDefault();
        if (dragOverId !== '__wing__') setDragOverId('__wing__');
      }}
      onDragLeave={e => {
        if (!editMode) return;
        if (e.currentTarget === e.target) setDragOverId(null);
      }}
      onDrop={e => {
        if (!editMode) return;
        e.preventDefault();
        setDragOverId(null);
        const dragId = e.dataTransfer.getData('text/esquadra-plugin') as PluginId;
        if (dragId) onReorder(dragId, side);
      }}
    >
      <div className="wing-head">
        <span className="wing-title">{title}</span>
        {editMode && (
          <GlassButton
            size="sm"
            material="clear"
            icon={<Plus size={13} />}
            iconPosition="start"
            onClick={e => {
              e.stopPropagation();
              onOpenCatalog(side);
            }}
            aria-label={`Add widget to ${side} wing`}
          >
            Add
          </GlassButton>
        )}
      </div>

      <div className="wing-scroll">
        {panels.map((inst, idx) => {
          const def = PLUGIN_MAP.get(inst.id);
          if (!def) return null;
          const isClockSpotlight = inst.id === 'clock';
          return (
            <section
              key={inst.id}
              className={`lg-module${isClockSpotlight ? ' lg-module-bare' : ''} size-${inst.size}${dragOverId === inst.id ? ' drop-before' : ''}`}
              draggable={editMode}
              onDragStart={e => {
                if (!editMode) return;
                e.dataTransfer.setData('text/esquadra-plugin', inst.id);
                e.dataTransfer.effectAllowed = 'move';
                e.currentTarget.classList.add('dragging');
              }}
              onDragEnd={e => {
                e.currentTarget.classList.remove('dragging');
                setDragOverId(null);
              }}
              onDragOver={e => {
                if (!editMode) return;
                e.preventDefault();
                e.stopPropagation();
                if (dragOverId !== inst.id) setDragOverId(inst.id);
              }}
              onDrop={e => {
                if (!editMode) return;
                e.preventDefault();
                e.stopPropagation();
                setDragOverId(null);
                const dragId = e.dataTransfer.getData('text/esquadra-plugin') as PluginId;
                if (dragId && dragId !== inst.id) onReorder(dragId, side, inst.id);
              }}
            >
              {(!isClockSpotlight || editMode) && (
                <header className="lg-mod-head">
                  {editMode && (
                    <span className="lg-drag-grip" title="Drag to reorder or move across wings">
                      <GripVertical size={13} />
                    </span>
                  )}
                  <span className="lg-mod-title">{def.title}</span>
                  {editMode && (
                    <span className="lg-mod-controls" onClick={e => e.stopPropagation()}>
                      <span className="size-pills" role="group" aria-label="Module size">
                        {SIZES.map(sz => (
                          <button
                            key={sz}
                            type="button"
                            className={`sz-pill${inst.size === sz ? ' on' : ''}`}
                            onClick={() => onResize(inst.id, sz)}
                            title={`Size ${sz.toUpperCase()}`}
                          >
                            {sz.toUpperCase()}
                          </button>
                        ))}
                      </span>
                      <button
                        type="button"
                        className="mod-icon-btn"
                        title={side === 'left' ? 'Move to right wing' : 'Move to left wing'}
                        aria-label="Move to opposite wing"
                        onClick={() => onMoveSide(inst.id)}
                      >
                        <ArrowLeftRight size={12} />
                      </button>
                      <button
                        type="button"
                        className="mod-icon-btn danger"
                        title="Hide widget"
                        aria-label={`Hide ${def.title}`}
                        onClick={() => onRemove(inst.id)}
                      >
                        <X size={12} />
                      </button>
                    </span>
                  )}
                  {!editMode && (
                    <span className="lg-mod-index">{String(idx + 1).padStart(2, '0')}</span>
                  )}
                </header>
              )}
              <div className="lg-mod-body">{def.render(ctx, inst.size)}</div>
            </section>
          );
        })}

        {panels.length === 0 && editMode && (
          <div className="wing-empty">
            <p>Wing is empty</p>
            <GlassButton
              size="sm"
              material="clear"
              icon={<Plus size={13} />}
              iconPosition="start"
              onClick={e => {
                e.stopPropagation();
                onOpenCatalog(side);
              }}
            >
              Add Widget
            </GlassButton>
          </div>
        )}
      </div>
    </aside>
  );
}
