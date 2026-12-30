import { useEffect, useState } from "react";
import { Input, Select } from "@/components/ui/primitives";
import { isPresetUnit, resolveUnitPreview, UNIT_PRESETS } from "@/lib/format";

const CUSTOM_UNIT_OPTION = "__custom__";

interface UnitSelectorProps {
  value: string;
  onChange: (next: string) => void;
}

export function UnitSelector({ value, onChange }: UnitSelectorProps) {
  const [customMode, setCustomMode] = useState(() => Boolean(value.trim()) && !isPresetUnit(value));

  useEffect(() => {
    if (value.trim() && !isPresetUnit(value)) {
      setCustomMode(true);
    } else if (!value.trim()) {
      setCustomMode((prev) => prev);
    } else {
      setCustomMode(false);
    }
  }, [value]);

  const selectValue = customMode ? CUSTOM_UNIT_OPTION : value.trim();

  return (
    <div className="space-y-1.5">
      <Select
        aria-label="单位选择"
        value={selectValue}
        onChange={(e) => {
          const picked = e.target.value;
          if (picked === CUSTOM_UNIT_OPTION) {
            setCustomMode(true);
            if (isPresetUnit(value)) {
              onChange("");
            }
          } else {
            setCustomMode(false);
            onChange(picked);
          }
        }}
      >
        {UNIT_PRESETS.map((preset) => (
          <option key={preset.value || "__empty__"} value={preset.value}>
            {preset.label}
          </option>
        ))}
        <option value={CUSTOM_UNIT_OPTION}>自定义单位...</option>
      </Select>

      {customMode && (
        <Input
          aria-label="自定义单位"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          placeholder="如：multiplier / micro_usd / days"
        />
      )}

      <p className="text-[11px] text-slate-500">{resolveUnitPreview(value)}</p>
    </div>
  );
}
