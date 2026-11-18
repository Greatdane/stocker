// What goes into src/stocker/web/static/vendor/echarts.custom.min.js, and nothing else.
// build.sh bundles this file; the page gets one global, `echarts`, holding what
// echarts/core exports (init, use, graphic, ...), with the parts below registered.
//
// To draw another kind of chart, add its module here, run build.sh, and add the
// new sha256 to the CHECKSUMS file beside the built file (build.sh prints it).

import { use } from "echarts/core";
import { BarChart, CandlestickChart, LineChart } from "echarts/charts";
import {
  GridComponent,
  LegendComponent,
  MarkLineComponent,
  MarkPointComponent,
  TooltipComponent, // brings the axis pointer with it
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";

use([
  LineChart,
  CandlestickChart,
  BarChart,
  GridComponent,
  TooltipComponent,
  MarkLineComponent,
  MarkPointComponent,
  LegendComponent,
  CanvasRenderer,
]);

export * from "echarts/core";
