# Primitive 2D Thermal Grid + RL Control

A deliberately simple college-project prototype. It is **not CFD** and should not be interpreted as engineering-grade thermal prediction.

## Components in the sketch

- Black boundary: room.
- Red rectangles (`rack=`): CPU racks, adding heat at a constant rate.. 
- Green rectangles (`fan=`): directional fans.
- White-outlined rectangle (`cooling=`): the cooling point/line. `mode=fixed` pulls cells toward its target temperature; `mode=exhaust` pulls cells toward ambient. Move it with x/y/w/h.

The cooling point is intentionally modeled as the blue cooling feature from the sketch. You can use fixed-temperature cooling or an exhaust-like sink.

## Requirements

- Python 3.9+ with Tkinter (included in the standard Windows Python installer)
- A C++17 compiler when the simulator needs to be rebuilt: Visual Studio C++ tools on Windows, or `g++` / `clang++` elsewhere

No `pip install` step is needed. The old `requirements.txt` contained packages that this project does not use.

## Run the UI

On Windows, open PowerShell in this folder and run:

```powershell
py ui.py
```

On macOS or Linux, run `python3 ui.py`. The UI checks the simulator executable and rebuilds it when necessary. On Windows it can use Visual Studio C++ tools, `g++`, or `clang++`.

Use **+ Rack**, **+ Fan**, and **+ Cooling** to add components. Select a component to edit its position, size, rack heat rate, fan direction (`up/down/left/right`) and flow strength, or cooling mode/strength/target temperature. Use **Remove selected component** to delete it. Save and click **Run simulation**. The right panel displays the computed temperature grid and component outlines. Coordinates use a normalized 0..100 room coordinate system.

## Run the C++ simulator directly

```bash
g++ -O2 -std=c++17 thermal_sim.cpp -o thermal_sim
./thermal_sim config.cfg temperature.csv
```

It prints one JSON object containing `average_rack_temp`, `max_rack_temp`, solver step count, and output path. The CSV contains the final temperature grid.

On Windows, run `py ui.py` to compile automatically. To compile manually with Visual Studio, open a **Developer Command Prompt for VS 2022** and run:

```bat
cl /nologo /O2 /EHsc /std:c++17 thermal_sim.cpp /Fe:thermal_sim.exe
thermal_sim.exe config.cfg temperature.csv
```

## Change config from Python / RL

`train.py` is a small reinforcement-learning agent (REINFORCE policy gradient, pure Python) that rearranges the layout in `config.cfg`. It moves every rack, fan and cooling unit and chooses each fan's direction; sizes, heat rates, strengths, cooling settings and room settings are left unchanged. Turning a fan between vertical and horizontal swaps its width and height.

```powershell
py train.py            # train; best layout goes to config_best.cfg
py train.py --apply    # also copy it into config.cfg (old file saved as config.cfg.bak)
py train.py --help     # iterations, batch size, learning rate, reward weights, ...
```

- **Policy:** each component's position is a Gaussian in logit space, squashed so the component always stays inside the room; each fan's direction is a softmax over up/down/left/right. One episode = one proposed layout.
- **Reward:** `-(average_rack_temp + hot_weight * max_rack_temp) - overlap_weight * overlap`. `overlap` penalises components covering each other, for example a cooling unit placed on top of a rack.
- **Update:** each iteration samples a batch of layouts, runs the simulator on them in parallel (in a temp folder, so `config.cfg` is not touched during training), normalises the rewards into advantages and takes an Adam step. The log also shows the policy's most likely ("greedy") layout and the best layout so far.

The interface the agent uses is:
1. Write candidate component coordinates and parameters to a config file.
2. Run `thermal_sim <config> <output.csv>`.
3. Parse JSON metrics from the last line of stdout.
4. Turn them into a reward and update the policy.

## Config syntax

```ini
rack=x,y,w,h,heat_rate
fan=x,y,w,h,direction,strength
cooling=x,y,w,h,mode,strength,target_temp
```

Valid fan directions: `up`, `down`, `left`, `right`. Cooling modes: `fixed`, `exhaust`.

## Simplifications / limitations

- Explicit 2D finite-difference heat diffusion, first-order upwind advection, constant rack heat source, simplified fan corridor, and simplified cooling sink.
- The exhaust mode removes heat toward ambient; fixed mode pulls toward a specified cold target.
- Component coordinates are normalized room coordinates; the temperature grid resolution is configurable.
- This is a prototype. It does not model pressure, turbulence, humidity, server chassis geometry, rack power in watts, or real fan curves.
