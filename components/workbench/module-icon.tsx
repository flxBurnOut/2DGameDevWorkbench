import { Film, Layers2, MousePointerClick, ToggleRight, UserRoundPen } from 'lucide-react';
import type { WorkbenchModuleIcon } from '@/lib/workbench/modules';

/** Drawing a character, making it move, animating object states, making an object respond. */
export function ModuleIcon({
  icon,
  className,
}: {
  icon: WorkbenchModuleIcon;
  className?: string;
}) {
  const Icon = icon === 'reference' ? UserRoundPen : icon === 'interactable' ? MousePointerClick
    : icon === 'interactable-motion' ? ToggleRight : icon === 'interaction-event' ? Layers2 : Film;
  return <Icon aria-hidden="true" className={className} />;
}
