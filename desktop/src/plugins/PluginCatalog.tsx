import {Check, Plus} from 'lucide-react';
import {
  GlassDialog,
  GlassDialogClose,
  GlassDialogContent,
  GlassDialogDescription,
  GlassDialogFooter,
  GlassDialogTitle,
} from '@/components/liquid-glass/glass-dialog';
import {GlassButton} from '@/components/liquid-glass';
import {PanelInstance, PluginId, WingSide} from '../bridge';
import {PLUGINS} from './registry';

type Props = {
  open: boolean;
  targetSide: WingSide;
  activePanels: PanelInstance[];
  onAdd: (id: PluginId, side: WingSide) => void;
  onClose: () => void;
};

export function PluginCatalog({open, targetSide, activePanels, onAdd, onClose}: Props) {
  const mounted = new Map(activePanels.map(p => [p.id, p.side]));

  return (
    <GlassDialog open={open} onOpenChange={v => { if (!v) onClose(); }}>
      <GlassDialogContent
        dim={0.62}
        tint={0.93}
        blur={24}
        optics={{frostMix: 1, dark: {tintColor: '#090e1c', tint: 0.93, borderAlpha: 0.34}}}
        className="lg-modal-dialog w-[min(560px,92vw)] max-h-[82vh] flex flex-col"
      >
        <div className="lg-modal-fill" aria-hidden="true" />
        <div className="lg-modal-body flex flex-col min-h-0">
          <GlassDialogTitle>Widget Catalog</GlassDialogTitle>
          <GlassDialogDescription>
            Adding to {targetSide === 'left' ? 'Left Wing' : 'Right Wing'} · {activePanels.length} of {PLUGINS.length} active
          </GlassDialogDescription>

          <div className="catalog-grid">
            {PLUGINS.map(plugin => {
              const side = mounted.get(plugin.id);
              const active = side !== undefined;
              return (
                <div key={plugin.id} className={`catalog-card${active ? ' mounted' : ''}`}>
                  <div className="catalog-card-top">
                    <strong>{plugin.title}</strong>
                    <span className="catalog-badge">
                      {active ? (side === 'left' ? 'Left' : 'Right') : 'Available'}
                    </span>
                  </div>
                  <p className="catalog-desc">{plugin.description}</p>
                  <div className="catalog-actions">
                    {active ? (
                      <span className="catalog-mounted">
                        <Check size={13} /> Active
                      </span>
                    ) : (
                      <GlassButton
                        size="sm"
                        material="tinted"
                        className="bg-sky-500/85 text-white"
                        icon={<Plus size={13} />}
                        iconPosition="start"
                        onClick={() => onAdd(plugin.id, targetSide)}
                      >
                        Add
                      </GlassButton>
                    )}
                  </div>
                </div>
              );
            })}
          </div>

          <GlassDialogFooter className="mt-4">
            <GlassDialogClose variant="quiet">Done</GlassDialogClose>
          </GlassDialogFooter>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  );
}
