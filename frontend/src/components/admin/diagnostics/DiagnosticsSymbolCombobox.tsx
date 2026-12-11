import React, { useMemo, useState } from "react";

export interface DiagnosticsSymbolOption {
  code: string;
  name: string;
  assetType: string;
}

interface DiagnosticsSymbolComboboxProps {
  options: DiagnosticsSymbolOption[];
  selectedCode: string;
  onSelect: (code: string) => void;
}

export const DiagnosticsSymbolCombobox: React.FC<DiagnosticsSymbolComboboxProps> = ({
  options,
  selectedCode,
  onSelect,
}) => {
  const [searchInput, setSearchInput] = useState<string>("");
  const [dropdownOpen, setDropdownOpen] = useState<boolean>(false);
  const [activeOptionIndex, setActiveOptionIndex] = useState<number>(-1);

  const filteredOptions = useMemo(() => {
    const q = searchInput.trim().toLowerCase();
    if (!q) return options.slice(0, 30);
    return options
      .filter((opt) => opt.code.toLowerCase().includes(q) || opt.name.toLowerCase().includes(q))
      .slice(0, 30);
  }, [options, searchInput]);

  const commitSelection = (code: string) => {
    const cleaned = code.trim().toUpperCase();
    if (!cleaned) return;
    setSearchInput("");
    setDropdownOpen(false);
    setActiveOptionIndex(-1);
    onSelect(cleaned);
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = searchInput.trim().toUpperCase();
    if (!cleaned) return;
    commitSelection(filteredOptions.length === 1 ? filteredOptions[0].code : cleaned);
  };

  return (
    <form onSubmit={handleSubmit} className="relative flex items-center gap-1.5">
      <div className="relative">
        <input
          type="text"
          role="combobox"
          aria-expanded={dropdownOpen && filteredOptions.length > 0}
          aria-autocomplete="list"
          aria-label="搜索或输入标的代码或名称"
          value={searchInput}
          onFocus={() => setDropdownOpen(true)}
          onBlur={() => {
            window.setTimeout(() => setDropdownOpen(false), 150);
          }}
          onChange={(e) => {
            setSearchInput(e.target.value);
            setDropdownOpen(true);
            setActiveOptionIndex(0);
          }}
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              setDropdownOpen(false);
              setActiveOptionIndex(-1);
              return;
            }
            if (!dropdownOpen || filteredOptions.length === 0) return;
            if (e.key === "ArrowDown") {
              e.preventDefault();
              setActiveOptionIndex((prev) => (prev < filteredOptions.length - 1 ? prev + 1 : 0));
            } else if (e.key === "ArrowUp") {
              e.preventDefault();
              setActiveOptionIndex((prev) => (prev > 0 ? prev - 1 : filteredOptions.length - 1));
            } else if (e.key === "Enter" && activeOptionIndex >= 0) {
              e.preventDefault();
              const target = filteredOptions[activeOptionIndex];
              if (target) commitSelection(target.code);
            }
          }}
          placeholder="搜索代码或名称（↑↓ 选择，Enter 确认）"
          className="w-64 rounded-md border border-slate-200 px-2.5 py-1.5 text-xs focus:border-slate-900 focus:outline-none"
        />
        {dropdownOpen && filteredOptions.length > 0 && (
          <ul
            role="listbox"
            className="absolute left-0 top-full z-20 mt-1 max-h-60 w-72 overflow-y-auto rounded-lg border border-slate-200 bg-white py-1 text-xs shadow-lg"
          >
            {filteredOptions.map((opt, idx) => (
              <li key={opt.code} role="option" aria-selected={idx === activeOptionIndex}>
                <button
                  type="button"
                  onMouseEnter={() => setActiveOptionIndex(idx)}
                  onMouseDown={(e) => {
                    e.preventDefault();
                    commitSelection(opt.code);
                  }}
                  className={`flex w-full items-center justify-between px-3 py-1.5 text-left ${
                    idx === activeOptionIndex
                      ? "bg-slate-900 text-white"
                      : opt.code === selectedCode
                        ? "bg-sky-50 font-semibold text-sky-800"
                        : "text-slate-800 hover:bg-slate-100"
                  }`}
                >
                  <span>
                    <span className="font-mono font-medium">{opt.code}</span> · {opt.name}
                  </span>
                  {opt.assetType && (
                    <span
                      className={`text-[10px] ${
                        idx === activeOptionIndex ? "text-slate-300" : "text-slate-400"
                      }`}
                    >
                      {opt.assetType}
                    </span>
                  )}
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
      <button
        type="submit"
        className="rounded-md bg-slate-900 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-slate-800"
      >
        诊断
      </button>
    </form>
  );
};
