// static/material_status.js

let globalTatData = [];
let globalInventory = [];
let currentTrendData = null;
let conversionChart = null;
let latestApiData = null;

let kpisExpanded = false;
let accordionsExpanded = false;

document.addEventListener('DOMContentLoaded', () => {
    fetchMaterialStatusData();

    const tatModalClose = document.getElementById('tatModalClose');
    if (tatModalClose) tatModalClose.addEventListener('click', closeTatModal);

    const tatModal = document.getElementById('tatModal');
    if (tatModal) {
        tatModal.addEventListener('click', (e) => {
            if (e.target === tatModal) closeTatModal();
        });
    }

    const summaryModalClose = document.getElementById('summaryModalClose');
    if (summaryModalClose) summaryModalClose.addEventListener('click', closeSummaryModal);

    const summaryModal = document.getElementById('summaryModal');
    if (summaryModal) {
        summaryModal.addEventListener('click', (e) => {
            if (e.target === summaryModal) closeSummaryModal();
        });
    }

    const tatShowMoreBtn = document.getElementById('tatShowMoreBtn');
    if (tatShowMoreBtn) {
        tatShowMoreBtn.addEventListener('click', () => {
            kpisExpanded = !kpisExpanded;
            renderTatKpis(globalTatData);
        });
    }

    const accShowMoreBtn = document.getElementById('accShowMoreBtn');
    if (accShowMoreBtn) {
        accShowMoreBtn.addEventListener('click', () => {
            accordionsExpanded = !accordionsExpanded;
            renderAccordions(globalInventory);
        });
    }

    const btnDayView = document.getElementById('btnDayView');
    const btnWeekView = document.getElementById('btnWeekView');

    if (btnDayView && btnWeekView) {
        btnDayView.addEventListener('click', () => {
            btnDayView.classList.add('active');
            btnWeekView.classList.remove('active');
            renderConversionChart('day');
        });

        btnWeekView.addEventListener('click', () => {
            btnWeekView.classList.add('active');
            btnDayView.classList.remove('active');
            renderConversionChart('week');
        });
    }
});

function fmtTons(value) {
    return Number(value || 0).toFixed(2) + " Tons";
}

function fmtTonsWithAuction(mainValue, auctionValue) {
    return `${Number(mainValue || 0).toFixed(2)} Tons (Auction Yard: ${Number(auctionValue || 0).toFixed(2)} Tons)`;
}

async function fetchMaterialStatusData() {
    try {
        const res = await fetch('/api/material_status_data');
        if (!res.ok) throw new Error("Failed to fetch data");

        const data = await res.json();
        latestApiData = data;

        const summary = data.summary || {};

        const fgAgeAvg = document.getElementById('fgAgeAvg');
        if (fgAgeAvg) fgAgeAvg.textContent = summary.fg_avg_age || "--";

        const wipAgeAvg = document.getElementById('wipAgeAvg');
        if (wipAgeAvg) wipAgeAvg.textContent = summary.wip_avg_age || "--";

        const fgTotalWt = document.getElementById('fgTotalWt');
        if (fgTotalWt) fgTotalWt.textContent = Number(summary.fg_total_weight || 0).toFixed(2) + " T";

        const wipTotalWt = document.getElementById('wipTotalWt');
        if (wipTotalWt) wipTotalWt.textContent = Number(summary.wip_total_weight || 0).toFixed(2) + " T";

        const ctlCoilsTotalWt = document.getElementById('ctlCoilsTotalWt');
        if (ctlCoilsTotalWt) {
            ctlCoilsTotalWt.textContent =
                Number(summary.total_ctl_coils || 0) + " | " +
                Number(summary.ctl_coil_total_weight || 0).toFixed(2) + " T";
        }

        const hrSlitterCoilsTotalWt = document.getElementById('hrSlitterCoilsTotalWt');
        if (hrSlitterCoilsTotalWt) {
            hrSlitterCoilsTotalWt.textContent =
                Number(summary.total_hr_slitter_coils || 0) + " | " +
                Number(summary.hr_slitter_coil_total_weight || 0).toFixed(2) + " T";
        }

        const hrSlittedCoilsTotalWt = document.getElementById('hrSlittedCoilsTotalWt');
        if (hrSlittedCoilsTotalWt) {
            hrSlittedCoilsTotalWt.textContent =
                Number(summary.total_hr_slitted_coils || 0) + " | " +
                Number(summary.hr_slitted_coil_total_weight || 0).toFixed(2) + " T";
        }

        const fgPrimeWt = document.getElementById('fgPrimeWt');
        if (fgPrimeWt) fgPrimeWt.textContent = fmtTons(summary.fg_total_weight);

        const wipPrimaryWt = document.getElementById('wipPrimaryWt');
        if (wipPrimaryWt) wipPrimaryWt.textContent = fmtTons(summary.wip_total_weight);

        const psfsCoilsWt = document.getElementById('psfsCoilsWt');
        if (psfsCoilsWt) {
            psfsCoilsWt.textContent =
                Number(summary.psfs_coil_count || 0) + " | " +
                fmtTons(summary.psfs_coil_total_weight);
        }

        const blankMaterialWt = document.getElementById('blankMaterialWt');
        if (blankMaterialWt) blankMaterialWt.textContent = fmtTons(summary.blank_total_weight);

        const defectiveWt = document.getElementById('defectiveWt');
        if (defectiveWt) {
            defectiveWt.textContent = fmtTonsWithAuction(
                summary.defective_total_weight,
                summary.defective_auction_yard_weight
            );
        }

        const endCutWt = document.getElementById('endCutWt');
        if (endCutWt) {
            endCutWt.textContent = fmtTonsWithAuction(
                summary.end_cut_total_weight,
                summary.end_cut_auction_yard_weight
            );
        }

        const mixPlateWt = document.getElementById('mixPlateWt');
        if (mixPlateWt) {
            mixPlateWt.textContent = fmtTonsWithAuction(
                summary.mix_plate_total_weight,
                summary.mix_plate_auction_yard_weight
            );
        }

        const todayFgConv = document.getElementById('todayFgConv');
        if (todayFgConv && data.trends) todayFgConv.textContent = fmtTons(data.trends.today_fg);

        const todayWipConv = document.getElementById('todayWipConv');
        if (todayWipConv && data.trends) todayWipConv.textContent = fmtTons(data.trends.today_wip);

        if (data.trends) {
            currentTrendData = data.trends;
            renderConversionChart('day');
        }

        const trackingSinceEl = document.getElementById('tatSince');
        if (trackingSinceEl && data.tracking_since !== "N/A") {
            trackingSinceEl.textContent = `(Calculated since: ${data.tracking_since})`;
        }

        globalInventory = data.inventory || [];
        renderAccordions(globalInventory);

        globalTatData = data.tat_kpis || [];
        renderTatKpis(globalTatData);

    } catch (err) {
        console.error(err);
        const grid = document.getElementById('tatKpiGrid');
        if (grid) grid.innerHTML = `<p class="text-secondary col-12">Failed to load analytics.</p>`;
    }
}

function renderConversionChart(view) {
    if (!window.ApexCharts || !currentTrendData) return;

    const chartDiv = document.querySelector("#conversionChart");
    if (!chartDiv) return;

    const isDay = view === 'day';
    const categories = isDay ? currentTrendData.day_labels : currentTrendData.week_labels;
    const fgData = isDay ? currentTrendData.day_fg : currentTrendData.week_fg;
    const wipData = isDay ? currentTrendData.day_wip : currentTrendData.week_wip;

    const options = {
        chart: {
            type: 'area',
            height: 280,
            toolbar: { show: false },
            background: 'transparent',
            fontFamily: 'inherit',
            animations: { enabled: true, easing: 'easeinout', speed: 800 }
        },
        colors: ['#10b981', '#f59e0b'],
        dataLabels: { enabled: false },
        stroke: { curve: 'smooth', width: 3 },
        fill: {
            type: 'gradient',
            gradient: { shadeIntensity: 1, opacityFrom: 0.4, opacityTo: 0.05, stops: [0, 100] }
        },
        series: [
            { name: 'Converted to FG (Tons)', data: fgData || [] },
            { name: 'Converted to WIP (Tons)', data: wipData || [] }
        ],
        xaxis: {
            categories: categories || [],
            labels: { style: { colors: '#8D8F99' } },
            axisBorder: { show: false },
            axisTicks: { show: false },
            tooltip: { enabled: false }
        },
        yaxis: {
            labels: {
                style: { colors: '#8D8F99' },
                formatter: (val) => Number(val || 0).toFixed(0) + " T"
            }
        },
        grid: {
            borderColor: 'rgba(128,128,128,0.1)',
            strokeDashArray: 4,
        },
        legend: {
            position: 'top',
            horizontalAlign: 'right',
            labels: { colors: 'var(--text-secondary)' }
        },
        tooltip: {
            theme: 'dark',
            y: {
                formatter: function (val) {
                    return Number(val || 0).toFixed(2) + " Tons";
                }
            }
        }
    };

    if (conversionChart) {
        conversionChart.updateOptions(options);
    } else {
        conversionChart = new ApexCharts(chartDiv, options);
        conversionChart.render();
    }
}

window.exportTableToExcel = function(tableId, filename) {
    if (!window.XLSX) {
        alert("Excel export library is still loading. Please try again in a moment.");
        return;
    }

    const table = document.getElementById(tableId);
    if (!table) return;

    const headers = [];
    table.querySelectorAll('thead th').forEach(th => headers.push(th.innerText.trim()));

    const data = [];
    table.querySelectorAll('tbody tr').forEach(tr => {
        if (tr.style.display !== 'none') {
            const rowData = {};
            tr.querySelectorAll('td').forEach((td, i) => {
                if (headers[i]) rowData[headers[i]] = td.innerText.trim();
            });
            data.push(rowData);
        }
    });

    const tfoot = table.querySelector('tfoot tr');
    if (tfoot) {
        const rowData = {};
        let headerIdx = 0;
        tfoot.querySelectorAll('th, td').forEach(cell => {
            let colspan = parseInt(cell.getAttribute('colspan') || '1');
            rowData[headers[headerIdx]] = cell.innerText.trim();
            headerIdx += colspan;
        });
        data.push(rowData);
    }

    const ws = XLSX.utils.json_to_sheet(data, { header: headers });

    const colWidths = headers.map(h => ({ wch: Math.max(h.length + 2, 12) }));
    data.forEach(row => {
        headers.forEach((h, i) => {
            const cellVal = row[h] ? row[h].toString() : '';
            if (cellVal.length > colWidths[i].wch) {
                colWidths[i].wch = Math.min(cellVal.length + 2, 50);
            }
        });
    });
    ws['!cols'] = colWidths;

    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, "Data");
    XLSX.writeFile(wb, filename + ".xlsx");
};

window.exportKpiExcel = function(index) {
    if (!window.XLSX) return;

    const kpi = globalTatData[index];
    if (!kpi) return;

    const data = kpi.records.map(r => ({
        "Batch": r.batch,
        "Plate/Coil ID": r.item_id,
        "Current Bin": r.bin,
        "SLocation": r.slocation,
        "Material Number": r.material_number,
        "Weight": r.weight,
        "Specific Duration": r.display
    }));

    data.push({
        "Batch": "",
        "Plate/Coil ID": "",
        "Current Bin": "",
        "SLocation": "",
        "Material Number": "Total Weight:",
        "Weight": Number(kpi.total_weight || 0).toFixed(2),
        "Specific Duration": ""
    });

    const ws = XLSX.utils.json_to_sheet(data);
    ws['!cols'] = [
        { wch: 15 },
        { wch: 24 },
        { wch: 18 },
        { wch: 14 },
        { wch: 18 },
        { wch: 15 },
        { wch: 25 }
    ];

    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, "TAT_Records");
    XLSX.writeFile(wb, `${kpi.transition}_TAT.xlsx`);
};

function renderTatKpis(kpis) {
    const grid = document.getElementById('tatKpiGrid');
    if (!grid) return;

    grid.innerHTML = '';

    const tatShowMoreContainer = document.getElementById('tatShowMoreContainer');

    if (!kpis || kpis.length === 0) {
        grid.innerHTML = `<p class="text-secondary col-12" style="padding: 12px;">No state change history detected yet.</p>`;
        if (tatShowMoreContainer) tatShowMoreContainer.style.display = 'none';
        return;
    }

    const displayKpis = kpisExpanded ? kpis : kpis.slice(0, 4);

    displayKpis.forEach((kpi) => {
        const globalIndex = globalTatData.indexOf(kpi);
        const card = document.createElement('div');

        const transLower = String(kpi.transition || '').toLowerCase();
        const isToFinished = transLower.endsWith('finished status') || transLower.includes('→ finished status');
        const themeClass = isToFinished ? 'tat-card-green' : 'tat-card-red';

        card.className = `bento-card col-3 tat-card ${themeClass}`;
        card.onclick = () => openTatModal(globalIndex);

        const totalWtStr = Number(kpi.total_weight || 0).toFixed(2);

        card.innerHTML = `
            <button class="ms-export-icon-btn" onclick="event.stopPropagation(); exportKpiExcel(${globalIndex})" title="Direct Excel Export">
                <i data-lucide="download" style="width:14px;height:14px;"></i>
            </button>
            <div class="tat-route">${kpi.transition}</div>
            <div class="tat-metrics">
                <span class="tat-hours">${kpi.avg_duration}</span>
                <div class="tat-card-right-stats">
                    <span class="tat-count">${kpi.occurrences} records</span>
                    <span class="tat-weight">Wt: ${totalWtStr}</span>
                </div>
            </div>
        `;

        grid.appendChild(card);
    });

    if (tatShowMoreContainer) {
        if (kpis.length > 4) {
            tatShowMoreContainer.style.display = 'flex';
            const btn = document.getElementById('tatShowMoreBtn');
            if (btn) btn.innerText = kpisExpanded ? 'Show Less' : `Show More (${kpis.length - 4} more)`;
        } else {
            tatShowMoreContainer.style.display = 'none';
        }
    }

    if (window.lucide) lucide.createIcons();
}

function openTatModal(index) {
    const kpi = globalTatData[index];
    if (!kpi) return;

    const titleEl = document.getElementById('tatModalTitle');
    if (titleEl) titleEl.textContent = kpi.transition;

    const tbody = document.getElementById('tatModalBody');
    if (tbody) {
        tbody.innerHTML = (kpi.records || []).map(record => `
            <tr>
                <td><strong>${record.batch || ''}</strong></td>
                <td><strong>${record.item_id || ''}</strong></td>
                <td>${record.bin || ''}</td>
                <td>${record.slocation || ''}</td>
                <td>${record.material_number || ''}</td>
                <td>${Number(record.weight || 0).toFixed(2)}</td>
                <td style="color: var(--brand-accent); font-weight: 600;">${record.display || '--'}</td>
            </tr>
        `).join('');
    }

    const totalWeight = Number(kpi.total_weight || 0).toFixed(2);
    const totalWtEl = document.getElementById('tatModalTotalWeight');
    if (totalWtEl) totalWtEl.textContent = totalWeight;

    const modal = document.getElementById('tatModal');
    if (modal) modal.classList.add('open');
}

function closeTatModal() {
    const modal = document.getElementById('tatModal');
    if (modal) modal.classList.remove('open');
}

window.openSummaryModal = function(type) {
    let title = 'Summary';
    let filteredItems = [];

    if (type === 'FG') {
        title = 'Finished Goods Summary';
        filteredItems = globalInventory.filter(item => item.is_fg === true);
    } else if (type === 'WIP') {
        title = 'WIP Summary';
        filteredItems = globalInventory.filter(item => item.is_wip === true);
    } else if (type === 'DEFECTIVE') {
        title = 'Defective Summary';
        filteredItems = globalInventory.filter(item =>
            ['DEFECTIVE', 'PLATE_DEFECTIVE', 'COIL_DEFECTIVE'].includes(item.special_category)
        );
    } else if (type === 'END_CUT') {
        title = 'End Cut Summary';
        filteredItems = globalInventory.filter(item => item.special_category === 'END_CUT');
    } else if (type === 'P_MIX') {
        title = 'Mix Plates Summary';
        filteredItems = globalInventory.filter(item => item.special_category === 'P_MIX');
    } else if (type === 'AUCTION_YARD') {
        title = 'Auction Yard Summary';
        filteredItems = globalInventory.filter(item => item.is_ayrd === true);
    } else if (type === 'CTL_COILS') {
        title = 'Total CTL Coils Summary';
        filteredItems = globalInventory.filter(item => item.is_ctl_coil === true);
    } else if (type === 'HR_SLITTER_COILS') {
        title = 'HR Slitter Coils Summary';
        filteredItems = globalInventory.filter(item => item.is_hr_slitter_coil === true);
    } else if (type === 'HR_SLITTED_COILS') {
        title = 'HR Slitted Coils Summary';
        filteredItems = globalInventory.filter(item => item.is_hr_slitted_coil === true);
    }

    const titleEl = document.getElementById('summaryModalTitle');
    if (titleEl) titleEl.textContent = title;

    const statusGroups = {};
    let totalWeight = 0;

    filteredItems.forEach(item => {
        const st =
            item.display_group_label ||
            item.material_status ||
            item.special_label ||
            item.category ||
            'Unknown';

        if (!statusGroups[st]) statusGroups[st] = 0;

        statusGroups[st] += Number(item.weight) || 0;
        totalWeight += Number(item.weight) || 0;
    });

    const summaryTbody = document.getElementById('summaryModalStatusBody');
    if (summaryTbody) {
        summaryTbody.innerHTML = Object.keys(statusGroups).sort().map(st => `
            <tr>
                <td><strong>${st}</strong></td>
                <td style="text-align: right; color: var(--brand-accent); font-weight: 600;">${statusGroups[st].toFixed(2)}</td>
            </tr>
        `).join('');
    }

    const totalWtEl = document.getElementById('summaryModalTotalWeight');
    if (totalWtEl) totalWtEl.textContent = totalWeight.toFixed(2) + ' Tons';

    const detailTbody = document.getElementById('summaryModalDetailBody');
    if (detailTbody) {
        detailTbody.innerHTML = filteredItems.map(item => `
            <tr>
                <td><strong>${item.batch || ''}</strong></td>
                <td>${item.type || ''}</td>
                <td><strong>${item.plate_id || ''}</strong></td>
                <td>${item.bin || ''}</td>
                <td>${item.slocation || ''}</td>
                <td>${item.material_status || item.display_group_label || ''}</td>
                <td>${Number(item.weight || 0).toFixed(2)}</td>
                <td>${item.entry_time || ''}</td>
            </tr>
        `).join('');
    }

    const modal = document.getElementById('summaryModal');
    if (modal) modal.classList.add('open');
};

function closeSummaryModal() {
    const modal = document.getElementById('summaryModal');
    if (modal) modal.classList.remove('open');
}

function renderAccordions(inventory) {
    const container = document.getElementById('statusAccordions');
    if (!container) return;

    container.innerHTML = '';

    const accShowMoreContainer = document.getElementById('accShowMoreContainer');

    if (!inventory || inventory.length === 0) {
        container.innerHTML = `<p class="text-secondary">No inventory found.</p>`;
        if (accShowMoreContainer) accShowMoreContainer.style.display = 'none';
        return;
    }

    const grouped = {};

    inventory.forEach(item => {
        const status =
            item.display_group_label ||
            item.material_status ||
            item.special_label ||
            item.category ||
            'Unknown';

        if (!grouped[status]) grouped[status] = [];
        grouped[status].push(item);
    });

    const allStatuses = Object.keys(grouped).sort();
    const displayStatuses = accordionsExpanded ? allStatuses : allStatuses.slice(0, 4);

    displayStatuses.forEach((status, idx) => {
        const items = grouped[status];
        const safeId = `status_${idx}_${status.replace(/[^a-zA-Z0-9]/g, '') || 'Blank'}`;

        const totalWeight = items.reduce((sum, item) => sum + (Number(item.weight) || 0), 0);

        const accordion = document.createElement('div');
        accordion.className = 'ms-accordion bento-card';
        accordion.style.padding = '0';

        accordion.innerHTML = `
            <div class="ms-accordion-header" onclick="toggleAccordion(this)">
                <div class="ms-accordion-title">
                    ${status}
                    <span class="ms-accordion-count">${items.length} items | ${totalWeight.toFixed(2)} Tons</span>
                </div>
                <i data-lucide="chevron-down" class="ms-accordion-icon"></i>
            </div>
            <div class="ms-accordion-body">
                <div class="ms-filters">
                    <input type="text" class="ms-filter-input filter-customer" placeholder="Filter by Customer..." data-target="table-${safeId}">
                    <input type="text" class="ms-filter-input filter-bay" placeholder="Filter by Bay (e.g. EF)..." data-target="table-${safeId}">
                    <input type="text" class="ms-filter-input filter-bin" placeholder="Filter by Bin..." data-target="table-${safeId}">
                    <input type="text" class="ms-filter-input filter-sloc" placeholder="Filter by SLocation..." data-target="table-${safeId}">
                    
                    <button class="ms-export-btn" onclick="exportTableToExcel('table-${safeId}', '${status}_Inventory')" style="flex-shrink: 0;">
                        <i data-lucide="download" style="width:14px;height:14px;"></i> Export Excel
                    </button>
                </div>
                <div class="ms-table-wrapper">
                    <table class="ms-table" id="table-${safeId}">
                        <thead>
                            <tr>
                                <th>Batch</th>
                                <th>Plate/Coil ID</th>
                                <th>Type</th>
                                <th>Bin</th>
                                <th>SLocation</th>
                                <th>Status</th>
                                <th>Customer</th>
                                <th>Weight</th>
                                <th>Aging</th>
                            </tr>
                        </thead>
                        <tbody>
                            ${items.map(item => `
                                <tr>
                                    <td><strong>${item.batch || ''}</strong></td>
                                    <td><strong>${item.plate_id || ''}</strong></td>
                                    <td>${item.type || ''}</td>
                                    <td class="cell-bin">${item.bin || ''}</td>
                                    <td class="cell-sloc">${item.slocation || ''}</td>
                                    <td>${item.material_status || item.display_group_label || ''}</td>
                                    <td class="cell-customer">${item.customer || ''}</td>
                                    <td class="cell-weight">${Number(item.weight || 0).toFixed(2)}</td>
                                    <td>${item.age_display || '--'}</td>
                                </tr>
                            `).join('')}
                        </tbody>
                    </table>
                </div>
            </div>
        `;

        container.appendChild(accordion);
    });

    if (accShowMoreContainer) {
        if (allStatuses.length > 4) {
            accShowMoreContainer.style.display = 'flex';
            const btn = document.getElementById('accShowMoreBtn');
            if (btn) btn.innerText = accordionsExpanded ? 'Show Less' : `Show More (${allStatuses.length - 4} more)`;
        } else {
            accShowMoreContainer.style.display = 'none';
        }
    }

    if (window.lucide) lucide.createIcons();
    attachFilterListeners();
}

window.toggleAccordion = function(headerEl) {
    if (!headerEl) return;
    const parent = headerEl.parentElement;
    if (parent) parent.classList.toggle('open');
};

function attachFilterListeners() {
    const inputs = document.querySelectorAll('.ms-filter-input');

    inputs.forEach(input => {
        input.addEventListener('input', (e) => {
            const tableId = e.target.getAttribute('data-target');
            if (!tableId) return;

            const table = document.getElementById(tableId);
            if (!table) return;

            const wrapper = e.target.closest('.ms-filters');
            if (!wrapper) return;

            const custInput = wrapper.querySelector('.filter-customer');
            const bayInput = wrapper.querySelector('.filter-bay');
            const binInput = wrapper.querySelector('.filter-bin');
            const slocInput = wrapper.querySelector('.filter-sloc');

            const searchCust = custInput ? custInput.value.toLowerCase() : '';
            const searchBay = bayInput ? bayInput.value.toLowerCase() : '';
            const searchBin = binInput ? binInput.value.toLowerCase() : '';
            const searchSloc = slocInput ? slocInput.value.toLowerCase() : '';

            const rows = table.querySelectorAll('tbody tr');

            rows.forEach(row => {
                const cellCustomer = row.querySelector('.cell-customer');
                const cellBin = row.querySelector('.cell-bin');
                const cellSloc = row.querySelector('.cell-sloc');

                const cust = cellCustomer ? cellCustomer.textContent.toLowerCase() : '';
                const bin = cellBin ? cellBin.textContent.toLowerCase() : '';
                const sloc = cellSloc ? cellSloc.textContent.toLowerCase() : '';

                const bayMatch = bin.includes(searchBay);
                const custMatch = cust.includes(searchCust);
                const binMatch = bin.includes(searchBin);
                const slocMatch = sloc.includes(searchSloc);

                row.style.display = bayMatch && custMatch && binMatch && slocMatch ? '' : 'none';
            });

            // Recalculate visible count and total weight, then update accordion header badge
            const accordion = wrapper.closest('.ms-accordion');
            if (accordion) {
                const countBadge = accordion.querySelector('.ms-accordion-count');
                if (countBadge) {
                    let visibleCount = 0;
                    let visibleWeight = 0;
                    const allRows = table.querySelectorAll('tbody tr');
                    allRows.forEach(row => {
                        if (row.style.display !== 'none') {
                            visibleCount++;
                            const wCell = row.querySelector('.cell-weight');
                            if (wCell) visibleWeight += parseFloat(wCell.textContent) || 0;
                        }
                    });
                    countBadge.textContent = `${visibleCount} items | ${visibleWeight.toFixed(2)} Tons`;
                }
            }
        });
    });
}