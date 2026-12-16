"""Innovus power routing for the Sky130 simple_por and ef_io supply taps.

The project schedules these operations after IO placement and before export,
respectively. The PoR uses an MX instance named por above IO_FILLER_POR_TAP.
"""

from hammer.vlsi import HammerTool

from .lvs_compat import compatibility_enabled


def repair_io_power(tool: HammerTool) -> None:
    """Bridge same-net quiet rails and complete the mixed-library PoR connection."""
    tool.append(QUIET_VDDIO)
    if compatibility_enabled(tool):
        # update_power_vias -between_selected_wires cannot see the macro rail.
        tool.append(POR_VDDIO)


SIMPLE_POR_POWER = r'''
########################################################################
# Route simple_por PG pins.
#
# Must run after:
#   - the PoR has been placed and fixed
#   - the IO ring/fillers have been created
#   - the VDD/VSS power rings have been created
#
# All coordinates below are relative to the placed PoR origin and
# reproduce the routing in ofo-hv-routing.def.
########################################################################

set por_inst "por"

set por_objs [get_db insts $por_inst]
if {[llength $por_objs] != 1} {
    error [format \
        "Expected exactly one PoR instance named '%s'; found %d" \
        $por_inst [llength $por_objs]]
}

set por_obj [lindex $por_objs 0]

if {[get_db $por_obj .place_status] ne "fixed"} {
    error "PoR instance '$por_inst' must be fixed before power routing"
}

if {[get_db $por_obj .orient] ne "mx"} {
    error [format \
        "PoR instance '%s' must have mx orientation; found '%s'" \
        $por_inst [get_db $por_obj .orient]]
}

lassign [lindex [get_db $por_obj .location] 0] por_x por_y

puts [format \
    "route_por_power: PoR origin={%.3f %.3f}" \
    $por_x $por_y]


########################################################################
# Logical PG attachment
#
# These are safe to retain even when the same associations are expressed
# by CPF, because they make the intended macro-pin mapping explicit.
########################################################################

connect_global_net VDDIO \
    -type pg_pin \
    -pin_base_name vdd3v3 \
    -single_inst $por_inst \
    -override \
    -verbose

connect_global_net VDD \
    -type pg_pin \
    -pin_base_name vdd1v8 \
    -single_inst $por_inst \
    -override \
    -verbose

connect_global_net VSS \
    -type pg_pin \
    -pin_base_name vss3v3 \
    -single_inst $por_inst \
    -override \
    -verbose

connect_global_net VSS \
    -type pg_pin \
    -pin_base_name vss1v8 \
    -single_inst $por_inst \
    -override \
    -verbose


########################################################################
# Create a fixed SPECIALNET wire segment.
########################################################################

proc por_create_shape {net layer width x1 y1 x2 y2} {
    puts [format \
        "route_por_power: %-5s %-4s width=%.3f {%8.3f %8.3f} -> {%8.3f %8.3f}" \
        $net $layer $width $x1 $y1 $x2 $y2]

    return [create_shape \
        -net $net \
        -layer $layer \
        -path_segment [list $x1 $y1 $x2 $y2] \
        -width $width \
        -status FIXED]
}


########################################################################
# Add vias only between local wires belonging to one net.
#
# The area includes:
#   - the newly created PoR route
#   - the existing filler bus or power ring
#
# Selecting a local area avoids adding vias throughout the entire chip.
########################################################################

proc por_add_local_vias {
    net bottom_layer top_layer llx lly urx ury
} {
    set area [list $llx $lly $urx $ury]

    set local_wires [get_obj_in_area \
        -obj_type special_wire \
        -areas $area \
        -layers [list $bottom_layer $top_layer]]

    if {[llength $local_wires] == 0} {
        error [format \
            "No special wires found for %s in area %s on {%s %s}" \
            $net $area $bottom_layer $top_layer]
    }

    set net_wires [get_db $local_wires \
        -if ".net.name == $net"]

    if {[llength $net_wires] < 2} {
        error [format \
            "Expected at least two %s special wires in area %s on {%s %s}; found %d" \
            $net $area $bottom_layer $top_layer \
            [llength $net_wires]]
    }

    deselect_obj -all
    select_obj $net_wires

    update_power_vias \
        -add_vias true \
        -between_selected_wires true \
        -bottom_layer $bottom_layer \
        -top_layer $top_layer \
        -orthogonal_only false

    deselect_obj -all
}


########################################################################
# VDDIO: por/vdd3v3
#
# PoR pin is met4.
#
# The short met4 segment touches the macro pin. It drops to a vertical
# met3 trunk, which reaches the VDDIO met4 bus in the 20 um IO filler.
#
# Old absolute DEF geometry:
#   met3: x=3277.200, y=175.565..247.835, width=1.000
#   met4: y=247.035, x=3277.370..3282.005, width=1.600
########################################################################

set vddio_m3_x  [expr {$por_x - 4.440}]
set vddio_m3_y0 [expr {$por_y - 70.395}]
set vddio_m3_y1 [expr {$por_y +  1.875}]

set vddio_m4_x0 [expr {$por_x - 4.270}]
set vddio_m4_x1 [expr {$por_x + 0.365}]
set vddio_m4_y  [expr {$por_y + 1.075}]

por_create_shape \
    VDDIO met3 1.000 \
    $vddio_m3_x $vddio_m3_y0 \
    $vddio_m3_x $vddio_m3_y1

por_create_shape \
    VDDIO met4 1.600 \
    $vddio_m4_x0 $vddio_m4_y \
    $vddio_m4_x1 $vddio_m4_y

por_add_local_vias \
    VDDIO met3 met4 \
    [expr {$por_x - 5.500}] \
    [expr {$por_y - 71.500}] \
    [expr {$por_x + 1.500}] \
    [expr {$por_y +  3.000}]


########################################################################
# VSS 3.3 V: por/vss3v3
#
# PoR pin is met4.
#
# The short met4 segment touches the wide macro pin. It drops to met3
# and reaches the VSS met4 bus in the same 20 um IO filler.
#
# Old absolute DEF geometry:
#   met3: x=3275.460, y=169.515..250.975, width=1.000
#   met4: y=250.175, x=3274.960..3283.250, width=1.600
########################################################################

set vss33_m3_x  [expr {$por_x - 6.180}]
set vss33_m3_y0 [expr {$por_y - 76.445}]
set vss33_m3_y1 [expr {$por_y +  5.015}]

set vss33_m4_x0 [expr {$por_x - 6.680}]
set vss33_m4_x1 [expr {$por_x + 1.610}]
set vss33_m4_y  [expr {$por_y + 4.215}]

por_create_shape \
    VSS met3 1.000 \
    $vss33_m3_x $vss33_m3_y0 \
    $vss33_m3_x $vss33_m3_y1

por_create_shape \
    VSS met4 1.600 \
    $vss33_m4_x0 $vss33_m4_y \
    $vss33_m4_x1 $vss33_m4_y

por_add_local_vias \
    VSS met3 met4 \
    [expr {$por_x - 7.500}] \
    [expr {$por_y - 77.500}] \
    [expr {$por_x + 2.500}] \
    [expr {$por_y +  6.000}]


########################################################################
# VDD 1.8 V: por/vdd1v8
#
# The pin is on met4 near the right side of the PoR. A vertical met4
# block wire reaches the met5 VDD ring directly below it.
#
# Old absolute DEF geometry:
#   met4: x=3336.595, y=215.965..247.020, width=1.890
#   met4/met5 via near y=222.465
########################################################################

set vdd18_m4_x  [expr {$por_x + 54.955}]
set vdd18_m4_y0 [expr {$por_y - 29.995}]
set vdd18_m4_y1 [expr {$por_y +  1.060}]

por_create_shape \
    VDD met4 1.890 \
    $vdd18_m4_x $vdd18_m4_y0 \
    $vdd18_m4_x $vdd18_m4_y1

por_add_local_vias \
    VDD met4 met5 \
    [expr {$por_x + 53.000}] \
    [expr {$por_y - 31.000}] \
    [expr {$por_x + 57.500}] \
    [expr {$por_y +  2.000}]


########################################################################
# VSS 1.8 V: por/vss1v8
#
# The macro pin is on met1 and projects slightly below the nominal
# macro boundary after mx reflection.
#
# The old DEF used:
#   - a short met1 segment out of the pin
#   - a met2 vertical segment
#   - custom elongated M2/M3, M3/M4, and M4/M5 via pillars
#
# Here we build equivalent overlapping metal columns and let Innovus
# generate legal via arrays between them.
########################################################################

set vss18_x      [expr {$por_x - 1.240}]
set vss18_y0     [expr {$por_y - 13.995}]
set vss18_y1     [expr {$por_y -  1.030}]

set vss18_m1_x0  [expr {$por_x - 1.540}]
set vss18_m1_x1  [expr {$por_x + 0.290}]
set vss18_m1_y   [expr {$por_y - 1.375}]

# Short met1 access from the vss1v8 macro pin.
por_create_shape \
    VSS met1 0.690 \
    $vss18_m1_x0 $vss18_m1_y \
    $vss18_m1_x1 $vss18_m1_y

# Vertical stacked-metal pillar into the VSS ring.
por_create_shape \
    VSS met2 0.600 \
    $vss18_x $vss18_y0 \
    $vss18_x $vss18_y1

por_create_shape \
    VSS met3 0.600 \
    $vss18_x $vss18_y0 \
    $vss18_x $vss18_y1

por_create_shape \
    VSS met4 1.420 \
    $vss18_x $vss18_y0 \
    $vss18_x $vss18_y1

por_create_shape \
    VSS met5 1.420 \
    $vss18_x $vss18_y0 \
    $vss18_x $vss18_y1

set vss18_area_llx [expr {$por_x - 2.500}]
set vss18_area_lly [expr {$por_y - 15.000}]
set vss18_area_urx [expr {$por_x + 1.000}]
set vss18_area_ury [expr {$por_y + 0.000}]

por_add_local_vias \
    VSS met1 met2 \
    $vss18_area_llx $vss18_area_lly \
    $vss18_area_urx $vss18_area_ury

por_add_local_vias \
    VSS met2 met3 \
    $vss18_area_llx $vss18_area_lly \
    $vss18_area_urx $vss18_area_ury

por_add_local_vias \
    VSS met3 met4 \
    $vss18_area_llx $vss18_area_lly \
    $vss18_area_urx $vss18_area_ury

por_add_local_vias \
    VSS met4 met5 \
    $vss18_area_llx $vss18_area_lly \
    $vss18_area_urx $vss18_area_ury


########################################################################
# Final report
########################################################################

puts "route_por_power: completed PoR PG routing"
puts "route_por_power: porb_h was intentionally left for normal routing"

deselect_obj -all
'''

QUIET_VDDIO = r'''
# Implement same-net quiet/main supply bindings on every connected IO slice.
# Instance names, locations and orientations come from the placed database;
# bridge endpoints come from the loaded LEF pins, not a padframe coordinate.
proc sky130_quiet_rect {rect} {
    if {[llength $rect] == 1} { set rect [lindex $rect 0] }
    if {[llength $rect] != 4} { error "Expected a rectangular IO supply shape: $rect" }
    return $rect
}

proc sky130_quiet_pin_rects {inst pin} {
    set layers [get_db $pin .pg_base_pin.physical_pins.layer_shapes -if {.layer.name == met4}]
    set result {}
    foreach shape [get_db $layers .shapes] {
        if {[get_db $shape .type] ne "rect"} {
            error "Quiet supply tie requires rectangular met4 pins on [get_db $inst .name]"
        }
        set local [sky130_quiet_rect [get_db $shape .rect]]
        lappend result [sky130_quiet_rect [get_transform_shapes -inst $inst -local_pt $local]]
    }
    return $result
}

proc sky130_quiet_bridge {quiet main} {
    # A 1 um bridge with 1 um overlap into both rails, on their shared axis.
    # Work in global coordinates so all orientations are handled identically.
    lassign $quiet qx0 qy0 qx1 qy1
    lassign $main mx0 my0 mx1 my1
    if {$qx0 < $mx1 && $mx0 < $qx1 && $qy0 < $my1 && $my0 < $qy1} {
        return [list 0 {}]
    }
    set xlo [expr {max($qx0,$mx0)}]
    set xhi [expr {min($qx1,$mx1)}]
    if {$xhi-$xlo >= 1.0 && min($qy1-$qy0,$my1-$my0) >= 1.0} {
        set x [expr {($xlo+$xhi)/2.0}]
        if {$qy1 <= $my0} { return [list [expr {$my0-$qy1}] [list [expr {$x-0.5}] [expr {$qy1-1.0}] [expr {$x+0.5}] [expr {$my0+1.0}]]] }
        if {$my1 <= $qy0} { return [list [expr {$qy0-$my1}] [list [expr {$x-0.5}] [expr {$my1-1.0}] [expr {$x+0.5}] [expr {$qy0+1.0}]]] }
    }
    set ylo [expr {max($qy0,$my0)}]
    set yhi [expr {min($qy1,$my1)}]
    if {$yhi-$ylo >= 1.0 && min($qx1-$qx0,$mx1-$mx0) >= 1.0} {
        set y [expr {($ylo+$yhi)/2.0}]
        if {$qx1 <= $mx0} { return [list [expr {$mx0-$qx1}] [list [expr {$qx1-1.0}] [expr {$y-0.5}] [expr {$mx0+1.0}] [expr {$y+0.5}]]] }
        if {$mx1 <= $qx0} { return [list [expr {$qx0-$mx1}] [list [expr {$mx1-1.0}] [expr {$y-0.5}] [expr {$qx0+1.0}] [expr {$y+0.5}]]] }
    }
    return {}
}

proc sky130_tie_quiet_vddio {} {
    set master sky130_ef_io__connect_vcchib_vccd_and_vswitch_vddio_and_vssio_vssa_vssd_slice_20um
    set insts [get_db insts -if ".base_cell.name == $master"]
    set created 0
    set separate 0
    foreach inst $insts {
        set quiet [get_db $inst .pg_pins -if {.base_name == VDDIO_Q}]
        set main [get_db $inst .pg_pins -if {.base_name == VDDIO}]
        if {[llength $quiet] != 1 || [llength $main] != 1} {
            error "Missing/ambiguous IO supply pins on [get_db $inst .name]"
        }
        set net [get_db $main .net]
        set quiet_net [get_db $quiet .net]
        if {$net eq "" || $quiet_net eq ""} {
            error "Unbound IO supply pin on [get_db $inst .name]; apply CPF before physical ties"
        }
        if {$net ne $quiet_net} {
            incr separate
            continue
        }
        set best {}
        foreach qrect [sky130_quiet_pin_rects $inst $quiet] {
            foreach mrect [sky130_quiet_pin_rects $inst $main] {
                set candidate [sky130_quiet_bridge $qrect $mrect]
                if {$candidate ne "" && ($best eq "" || [lindex $candidate 0] < [lindex $best 0])} {
                    set best $candidate
                }
            }
        }
        if {$best eq ""} { error "No legal quiet/main met4 bridge on [get_db $inst .name]" }
        lassign $best gap rect
        if {$rect eq ""} { continue }
        # The qualified library has adjacent rails. Refuse an unexpectedly
        # long crossing rather than connecting through other macro pins.
        if {$gap > 1.5 + 0.001} { error "Quiet/main IO rail gap changed on [get_db $inst .name]: $gap" }
        set exists 0
        foreach wire [get_obj_in_area -obj_type special_wire -areas [list $rect] -layers {met4}] {
            if {[get_db $wire .net] ne $net} {
                error "Another net crosses the quiet supply bridge on [get_db $inst .name]"
            }
            if {[get_db $wire .type] ne "rect"} { continue }
            lassign [sky130_quiet_rect [get_db $wire .rect]] x0 y0 x1 y1
            lassign $rect rx0 ry0 rx1 ry1
            if {$x0 <= $rx0 && $y0 <= $ry0 && $x1 >= $rx1 && $y1 >= $ry1} { set exists 1; break }
        }
        if {!$exists} {
            create_shape -net [get_db $net .name] -layer met4 -rect $rect -status fixed
            incr created
        }
    }
    puts "Quiet IO supply ties: created $created; preserved $separate separately bound quiet supplies"
}
sky130_tie_quiet_vddio
'''

POR_VDDIO = r'''
# Connect the existing PoR VDDIO met3 trunk to the met4 IO filler rail.
# IO_FILLER_POR_TAP is the stable instance name for the south PoR supply tap.
# The ordinary and connected 20 um slices share the lower VDDIO met4 rail.
proc sky130_connect_por_vddio {} {
    global sky130_por_vddio_via
    if {[info exists sky130_por_vddio_via]} { return }
    set por [get_db insts por]
    set filler [get_db insts IO_FILLER_POR_TAP]
    if {[llength $por] != 1 || [llength $filler] != 1} {
        error "PoR VDDIO repair requires one por and one IO_FILLER_POR_TAP"
    }
    if {[get_db $por .base_cell.name] ne "simple_por" || [string tolower [get_db $por .orient]] ne "mx"} {
        error "PoR VDDIO repair requires the expected simple_por master/orientation"
    }
    set tap_masters {
        sky130_ef_io__com_bus_slice_20um
        sky130_ef_io__connect_vcchib_vccd_and_vswitch_vddio_and_vssio_vssa_vssd_slice_20um
    }
    if {[get_db $filler .base_cell.name] ni $tap_masters ||
        [string tolower [get_db $filler .orient]] ne "r180"} {
        error "PoR VDDIO repair requires an R180 ordinary or connected 20 um supply tap"
    }
    lassign [lindex [get_db $por .location] 0] px py
    lassign [lindex [get_db $filler .bbox] 0] fx0 fy0 fx1 fy1
    if {abs($fx1-$fx0-20.0) > 0.001 || abs($fy1-$fy0-197.965) > 0.001} {
        error "PoR VDDIO repair filler dimensions changed"
    }
    set x [expr {$px-4.440}]
    # Local VDDIO met4 rail y=17.750..22.400, transformed by R180.
    set rail_lo [expr {$fy1-22.400}]
    set rail_hi [expr {$fy1-17.750}]
    set y [expr {($rail_lo+$rail_hi)/2.0}]
    # The selected 4x1 cut array has a 0.330 x 1.600 um metal enclosure.
    if {$x-0.165 < $fx0 || $x+0.165 > $fx1 ||
        $y-0.800 < $rail_lo || $y+0.800 > $rail_hi ||
        $y-0.800 < $py-70.395 || $y+0.800 > $py+1.875} {
        error "PoR VDDIO via does not fit the existing trunk/filler overlap"
    }
    set probe [list [list [expr {$x-0.01}] [expr {$y-0.01}] [expr {$x+0.01}] [expr {$y+0.01}]]]
    set wires [get_obj_in_area -obj_type special_wire -areas $probe -layers {met3}]
    set wires [get_db $wires -if ".net.name == VDDIO"]
    if {[llength $wires] != 1} { error "Expected one existing VDDIO met3 trunk at the repair point" }
    set existing [get_obj_in_area -obj_type special_via -areas $probe -layers {via3} -strict_via_inst_layer_check]
    if {[llength $existing]} {
        if {[llength [get_db $existing -if ".net.name == VDDIO"]] != [llength $existing]} {
            error "Another net has a via3 at the PoR VDDIO repair point"
        }
        set sky130_por_vddio_via [lindex $existing 0]
        puts "PoR VDDIO via3 already present at {$x $y}"
        return
    }
    set master [create_via_definition -via_rule M3M4_PR -row_column {4 1} \
        -cut_size {0.200 0.200} -cut_spacing {0.200 0.200} \
        -bottom_enclosure {0.065 0.100} -top_enclosure {0.065 0.100}]
    set sky130_por_vddio_via [create_via -via_def $master -location [list $x $y] \
        -net VDDIO -shape iowire -status fixed]
    if {$sky130_por_vddio_via eq ""} { error "Failed to create the PoR VDDIO via3" }
    puts "PoR VDDIO physical repair: via3 {$x $y}, 4x1 cuts, net VDDIO"
}
sky130_connect_por_vddio
'''
