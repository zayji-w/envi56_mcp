; ENVI 5.6 / IDL 8.8. File transport inside one ENVI desktop process.
; The timer dispatches a fixed set of ENVI API calls on the widget event thread.

function envi_mcp_bridge_pid
  compile_opt idl2
  catch, failure
  if failure ne 0 then begin
    catch, /cancel
    return, !null
  endif
  ; GetCurrentProcessId takes no parameters on Windows x64.
  return, call_external('kernel32.dll', 'GetCurrentProcessId', /ul_value)
end

pro envi_mcp_bridge_write, filename, body
  compile_opt idl2
  temporary = filename + '.tmp'
  unit = -1L
  catch, failure
  if failure ne 0 then begin
    message_text = !error_state.msg
    catch, /cancel
    if unit ge 0 then free_lun, unit
    message, message_text
  endif
  openw, unit, temporary, /get_lun
  printf, unit, json_serialize(body), format='(A)'
  free_lun, unit
  unit = -1L
  file_move, temporary, filename, /overwrite
end

function envi_mcp_bridge_id, object, prefix
  compile_opt idl2
  return, prefix + string(obj_valid(object, /get_heap_identifier), format='(I0)')
end

function envi_mcp_bridge_children, layer
  compile_opt idl2
  if ~obj_isa(layer, 'ENVIRasterLayer') then return, !null
  children = layer.GetLayer(/all, error=msg)
  if msg ne '' then message, msg
  return, children
end

function envi_mcp_bridge_roi, child
  compile_opt idl2
  roi = child.data
  return, hash('layer_id', envi_mcp_bridge_id(child, 'l'), 'type', 'enviroilayer', $
    'name', i18n_multibytetoutf8(roi.name), 'visible', boolean(child.hide eq 0), $
    'color', long(roi.color), 'path', !null)
end

function envi_mcp_bridge_layer, layer
  compile_opt idl2
  kind = strlowcase(obj_class(layer))
  if kind eq 'enviroilayer' then return, envi_mcp_bridge_roi(layer)
  result = hash('layer_id', envi_mcp_bridge_id(layer, 'l'), 'type', kind, $
    'name', i18n_multibytetoutf8(layer.name), 'visible', boolean(layer.hide eq 0), 'path', !null)
  if kind eq 'envirasterlayer' then begin
    raster = layer.data
    result['path'] = i18n_multibytetoutf8(raster.uri)
    result['band_count'] = raster.nbands
    result['width'] = raster.ncolumns
    result['height'] = raster.nrows
    result['bands'] = [long(layer.bands) + 1L]
    result['stretch'] = layer.quick_stretch
    result['transparency'] = long(layer.transparency)
    result['brightness'] = long(layer.brightness)
    result['contrast'] = long(layer.contrast)
    regions = list()
    children = envi_mcp_bridge_children(layer)
    foreach child, children do if obj_valid(child) then regions.Add, envi_mcp_bridge_roi(child)
    result['rois'] = regions
  endif
  if kind eq 'envivectorlayer' then begin
    vector = layer.data
    result['path'] = i18n_multibytetoutf8(vector.uri)
    result['color'] = long(layer.color)
    result['transparency'] = long(layer.transparency)
    result['thickness'] = float(layer.thickness)
    result['fill'] = boolean(layer.fill_interior ne 0)
    result['fill_color'] = long(layer.fill_color)
  endif
  return, result
end

function envi_mcp_bridge_result, context, view, index, layer
  compile_opt idl2
  return, hash('session_id', context.session_id, 'view_index', index, $
    'view_id', envi_mcp_bridge_id(view, 'v'), 'layer', envi_mcp_bridge_layer(layer))
end

function envi_mcp_bridge_normalize, filename
  compile_opt idl2
  ; Convert before examining separators: a Windows multibyte character can end in 0x5c.
  chars = byte(i18n_multibytetoutf8(filename))
  backslash = where(chars eq 92b, count)
  if count gt 0 then chars[backslash] = 47b
  return, strlowcase(string(chars))
end

function envi_mcp_bridge_file, args
  compile_opt idl2
  path = args['path']
  if size(path, /type) ne 7 then message, 'path must be a string'
  normalized = envi_mcp_bridge_normalize(path)
  if ~stregex(normalized, '^[a-z]:/[^/:]', /boolean) then message, 'An absolute local path is required'
  if strpos(strmid(normalized, 2), ':') ge 0 then message, 'An absolute local path is required'
  if ~file_test(path, /regular, /noexpand_path) then message, 'File is unavailable to ENVI'
  return, path
end

function envi_mcp_bridge_output, context, args, ext
  compile_opt idl2
  token = args['file_id']
  if ~stregex(token, '^[0-9a-f]{32}$', /boolean) then message, 'Invalid export token'
  path = context.root + '/exports/' + token + ext
  if file_test(path) then message, 'Export already exists'
  return, path
end

function envi_mcp_bridge_array, args, key
  compile_opt idl2
  values = args[key]
  if isa(values, 'LIST') then values = values.ToArray()
  if ~isa(values, /number) then message, 'Expected numeric array: ' + key
  return, [values]
end

function envi_mcp_bridge_style, context, view, index, original, args
  compile_opt idl2
  if ~obj_isa(original, 'ENVIRasterLayer') then message, 'Expected a raster layer'
  raster = original.data
  replace = !false
  if args.HasKey('bands') then begin
    bands = long(envi_mcp_bridge_array(args, 'bands')) - 1L
    if (n_elements(bands) ne 1) && (n_elements(bands) ne 3) then message, 'Use one gray or three RGB bands'
    if (min(bands) lt 0) || (max(bands) ge raster.nbands) then message, 'Band index out of range'
    replace = ~array_equal([long(original.bands)], bands)
  endif
  ; BANDS is read-only. Retain the source layer and all its ROI children.
  previous = envi_mcp_bridge_id(original, 'l')
  layer = original
  catch, failure
  if failure ne 0 then begin
    problem = !error_state.msg
    catch, /cancel
    if obj_valid(layer) && (layer ne original) then layer.Close
    message, problem
  endif
  if replace then begin
    layer = view.CreateLayer(raster, bands=bands)
    if ~array_equal([long(layer.bands)], bands) then message, 'ENVI did not apply the requested bands'
    layer.quick_stretch = original.quick_stretch
    layer.brightness = original.brightness
    layer.contrast = original.contrast
    layer.transparency = original.transparency
    layer.hide = original.hide
  endif
  if args.HasKey('stretch') then layer.quick_stretch = args['stretch']
  if args.HasKey('brightness') then layer.brightness = long(args['brightness'])
  if args.HasKey('contrast') then layer.contrast = long(args['contrast'])
  if args.HasKey('transparency') then layer.transparency = long(args['transparency'])
  result = envi_mcp_bridge_result(context, view, index, layer)
  result['source_layer_id'] = previous
  result['created'] = boolean(replace)
  if replace then original.hide = 1b
  return, result
end

function envi_mcp_bridge_new_roi, raster, args
  compile_opt idl2
  x = double(envi_mcp_bridge_array(args, 'xs'))
  y = double(envi_mcp_bridge_array(args, 'ys'))
  if (n_elements(x) ne n_elements(y)) || (n_elements(x) lt 1) then message, 'Invalid ROI coordinates'
  coord = args['coordinates']
  if coord eq 'pixel' then begin
    if (min(x) lt 0) || (max(x) ge raster.ncolumns) || (min(y) lt 0) || (max(y) ge raster.nrows) then $
      message, 'ROI pixel coordinates outside input raster'
  endif
  roi = ENVIROI(name=args['name'], color=byte(envi_mcp_bridge_array(args, 'color')))
  if args['geometry'] eq 'pixels' then begin
    if coord ne 'pixel' then message, 'Pixel ROI requires pixel coordinates'
    data = transpose([[long(x)],[long(y)]])
    if obj_valid(raster.spatialref) then roi.AddPixels, data, spatialref=raster.spatialref else roi.AddPixels, data
  endif else begin
    ref = raster.spatialref
    if ~obj_valid(ref) then message, 'Polygon ROI requires a georeferenced raster'
    if coord eq 'pixel' then begin
      ref.ConvertFileToMap, x, y, mx, my
    endif else begin
      mx = x
      my = y
    endelse
    roi.AddGeometry, transpose([[mx],[my]]), coord_sys=ref.coord_sys_str, /polygon
  endelse
  return, roi
end

function envi_mcp_bridge_regions, context, e, view, index, layer, operation, args
  compile_opt idl2
  if ~obj_isa(layer, 'ENVIRasterLayer') then message, 'Select the parent raster layer'
  raster = layer.data
  result = hash('session_id', context.session_id, 'view_id', envi_mcp_bridge_id(view, 'v'), $
    'view_index', index, 'parent_layer_id', envi_mcp_bridge_id(layer, 'l'))
  if operation eq 'list_rois' then begin
    children = envi_mcp_bridge_children(layer)
    items = list()
    foreach child, children do begin
      if obj_valid(child) then begin
        item = envi_mcp_bridge_roi(child)
        if args['include_counts'] then item['pixel_count'] = child.data.PixelCount(raster)
        items.Add, item
      endif
    endforeach
    result['rois'] = items
    return, result
  endif
  if operation eq 'create_roi' then begin
    roi = envi_mcp_bridge_new_roi(raster, args)
  endif else begin
    path = envi_mcp_bridge_file(args)
    rois = e.OpenROI(path)
    pos = long(args['roi_index'])
    if (pos lt 0) || (pos ge n_elements(rois)) then message, 'ROI index outside file'
    roi = rois[pos]
    roi_names = list()
    foreach candidate, rois do roi_names.Add, i18n_multibytetoutf8(candidate.name)
    result['file_rois'] = roi_names
  endelse
  count = roi.PixelCount(raster)
  if count le 0 then message, 'ROI contains no pixels in the target raster'
  child = layer.AddROI(roi)
  result['layer'] = envi_mcp_bridge_roi(child)
  result['pixel_count'] = count
  return, result
end

function envi_mcp_bridge_dispatch, context, e, operation, args
  compile_opt idl2
  views = e.GetView(/all)
  current_view = e.GetView()
  current_index = -1L
  index = -1L
  for vi = 0L, n_elements(views)-1L do begin
    if views[vi] eq current_view then current_index = vi
    if args.HasKey('view_id') then begin
      if args['view_id'] eq envi_mcp_bridge_id(views[vi], 'v') then index = vi
    endif
  endfor
  if current_index lt 0 then message, 'No active ENVI view'
  if operation eq 'state' then begin
    summaries = list()
    for vi = 0L, n_elements(views)-1L do begin
      view = views[vi]
      layers = view.GetLayer(/all, error=layer_error)
      if layer_error ne '' then message, layer_error
      entries = list()
      foreach layer, layers do begin
        if obj_valid(layer) then entries.Add, envi_mcp_bridge_layer(layer)
      endforeach
      summaries.Add, hash('view_index', vi, 'view_id', envi_mcp_bridge_id(view, 'v'), $
        'name', i18n_multibytetoutf8(view.name), 'layers', entries)
    endfor
    return, hash('state', 'ready', 'session_id', context.session_id, $
      'current_view_index', current_index, 'views', summaries)
  endif

  if args.HasKey('view_id') && (index lt 0) then message, 'Unknown or stale view_id'
  if args.HasKey('view_index') then begin
    requested = args['view_index']
    if ~isa(requested, /integer, /scalar) then message, 'view_index must be an integer'
    if (requested lt 0) || (requested ge n_elements(views)) then message, 'Unknown view_index'
    if (index ge 0) && (requested ne index) then message, 'The target ENVI view has changed'
    index = long(requested)
  endif
  if (operation eq 'open_raster') || (operation eq 'open_vector') || (operation eq 'export_view') then begin
    if index lt 0 then index = current_index
    view = views[index]
    if operation eq 'export_view' then begin
      dest = envi_mcp_bridge_output(context, args, '.tif')
      view.ChipToFile, dest, 'TIFF'
      return, hash('session_id', context.session_id, 'view_id', envi_mcp_bridge_id(view, 'v'), $
        'file_id', args['file_id'])
    endif
    path = envi_mcp_bridge_file(args)
    normalized = envi_mcp_bridge_normalize(file_expand_path(path))
    kind = (operation eq 'open_vector') ? 'ENVIVectorLayer' : 'ENVIRasterLayer'
    layers = view.GetLayer(/all, error=layer_error)
    if layer_error ne '' then message, layer_error
    foreach layer, layers do begin
      if obj_valid(layer) && obj_isa(layer, kind) then begin
        data = layer.data
        if envi_mcp_bridge_normalize(data.uri) eq normalized then begin
          if args.HasKey('show') then layer.hide = 0b
          result = envi_mcp_bridge_result(context, view, index, layer)
          result['reused'] = !true
          return, result
        endif
      endif
    endforeach
    if operation eq 'open_vector' then data = e.OpenVector(path) else data = e.OpenRaster(path)
    if n_elements(data) ne 1 then message, 'Choose a file ENVI opens as a single dataset'
    if ~obj_valid(data) then message, 'ENVI could not open the dataset'
    layer = view.CreateLayer(data)
    if ~obj_valid(layer) then message, 'ENVI could not create the layer'
    result = envi_mcp_bridge_result(context, view, index, layer)
    result['reused'] = !false
    return, result
  endif

  target = args['layer_id']
  for vi = 0L, n_elements(views)-1L do begin
    if (index ge 0) && (index ne vi) then continue
    view = views[vi]
    layers = view.GetLayer(/all, error=layer_error)
    if layer_error ne '' then message, layer_error
    foreach parent, layers do begin
      if ~obj_valid(parent) then continue
      layer = !null
      if envi_mcp_bridge_id(parent, 'l') eq target then begin
        layer = parent
      endif else begin
        children = envi_mcp_bridge_children(parent)
        foreach child, children do begin
          if obj_valid(child) then begin
            if envi_mcp_bridge_id(child, 'l') eq target then layer = child
          endif
        endforeach
      endelse
      if ~obj_valid(layer) then continue
      case operation of
        'set_layer_visibility': begin
          visible = args['visible']
          if ~isa(visible, /boolean, /scalar) then message, 'visible must be boolean'
          layer.hide = byte(~visible)
        end
        'zoom_to_layer': view.Zoom, /full_extent, layer=layer
        'raster_display': return, envi_mcp_bridge_style(context, view, vi, layer, args)
        'rename_layer': begin
          if obj_isa(layer, 'ENVIROILayer') then message, 'Use a raster or vector layer for rename'
          layer.name = args['name']
        end
        'move_layer': begin
          case args['direction'] of
            'top': layer.MoveToTop
            'bottom': layer.MoveToBottom
            'up': layer.MoveUp
            'down': layer.MoveDown
            else: message, 'Unknown layer direction'
          endcase
        end
        'remove_layer': begin
          if n_elements(envi_mcp_bridge_children(layer)) gt 0 then message, 'Remove or save attached ROIs first'
          result = envi_mcp_bridge_result(context, view, vi, layer)
          layer.Close
          result['removed'] = !true
          return, result
        end
        'vector_style': begin
          if ~obj_isa(layer, 'ENVIVectorLayer') then message, 'Expected a vector layer'
          if args.HasKey('color') then layer.color = byte(envi_mcp_bridge_array(args, 'color'))
          if args.HasKey('thickness') then layer.thickness = float(args['thickness'])
          if args.HasKey('fill_color') then layer.fill_color = byte(envi_mcp_bridge_array(args, 'fill_color'))
          if args.HasKey('fill') then layer.fill_interior = byte(args['fill'])
          if args.HasKey('transparency') then layer.transparency = float(args['transparency'])
        end
        'save_roi': begin
          if ~obj_isa(layer, 'ENVIROILayer') then message, 'Select an ROI layer'
          dest = envi_mcp_bridge_output(context, args, '.xml')
          roi = layer.data
          roi.Save, dest
          result = envi_mcp_bridge_result(context, view, vi, layer)
          result['file_id'] = args['file_id']
          return, result
        end
        'list_rois': return, envi_mcp_bridge_regions(context, e, view, vi, layer, operation, args)
        'create_roi': return, envi_mcp_bridge_regions(context, e, view, vi, layer, operation, args)
        'open_roi': return, envi_mcp_bridge_regions(context, e, view, vi, layer, operation, args)
        else: message, 'Unsupported ENVI bridge operation'
      endcase
      result = envi_mcp_bridge_result(context, view, vi, layer)
      if (operation eq 'zoom_to_layer') && obj_isa(layer, 'ENVIRasterLayer') then begin
        extent = view.GetExtent(data=layer, error=extent_error)
        if extent_error eq '' then begin
          result['extent'] = extent
          result['extent_units'] = 'layer_pixels'
        endif
      endif
      return, result
    endforeach
  endfor
  message, 'Layer is no longer present in the target view'
  return, !null
end

function envi_mcp_bridge_request, filename, request_id, context, e
  compile_opt idl2
  reply = hash('id', request_id, 'session_id', context.session_id, $
    'ok', !false, 'result', !null, 'error', !null)
  catch, failure
  if failure ne 0 then begin
    reply['error'] = i18n_multibytetoutf8(!error_state.msg)
    catch, /cancel
    return, reply
  endif
  info = file_info(filename)
  if info.size gt 65536 then message, 'Bridge request exceeds 64 KiB'
  request = json_parse(filename)
  if request['id'] ne request_id then message, 'Request ID does not match file name'
  if request['session_id'] ne context.session_id then message, 'ENVI session changed'
  if ~isa(request['deadline_at'], /number, /scalar) then message, 'Request needs a numeric deadline'
  if systime(/seconds) gt request['deadline_at'] then message, 'Request expired before ENVI began processing it'
  reply['result'] = envi_mcp_bridge_dispatch(context, e, request['operation'], request['args'])
  reply['ok'] = !true
  return, reply
end

pro envi_mcp_bridge_pump, context, e
  compile_opt idl2
  now = systime(/seconds)
  if now - context.last_heartbeat ge 1d then begin
    state = hash('protocol_version', 1L, 'session_id', context.session_id, 'pid', context.pid, $
      'engine_version', e.version, 'heartbeat_at', now, 'ui_connected', !true, $
      'response_encoding', 'utf-8', 'bridge_version', '0.7.0')
    envi_mcp_bridge_write, context.root + '/state.json', state
    context.last_heartbeat = now
  endif

  ; At most one request per event so GUI events get a chance to run in between.
  files = file_search(context.root + '/requests/*.json', /test_regular, count=count)
  for index = 0L, count-1L do begin
    filename = files[index]
    request_id = file_basename(filename, '.json')
    if stregex(request_id, '^[0-9a-f]{32}$', /boolean) then begin
      claimed = filename + '.working'
      response = context.root + '/responses/' + request_id + '.json'
      file_move, filename, claimed
      if ~file_test(response) then begin
        reply = envi_mcp_bridge_request(claimed, request_id, context, e)
        envi_mcp_bridge_write, response, reply
      endif
      file_delete, claimed
      context.last_request = systime(/seconds)
      break
    endif
  endfor
end

pro envi_mcp_bridge_event, event
  compile_opt idl2
  if tag_names(event, /structure_name) ne 'WIDGET_TIMER' then return
  base = event.top
  catch, failure
  if failure ne 0 then begin
    message_text = !error_state.msg
    catch, /cancel
    print, 'ENVI MCP bridge: ' + message_text
    if widget_info(base, /valid_id) then widget_control, base, timer=1.0
    return
  endif
  e = envi(/current)
  if ~obj_valid(e) then begin
    widget_control, base, /destroy
    return
  endif
  widget_control, base, get_uvalue=context
  envi_mcp_bridge_pump, context, e
  ; Short bursts of display calls need prompt readback, idle windows poll less.
  interval = (systime(/seconds)-context.last_request lt 3d) ? 0.06 : 0.30
  widget_control, base, set_uvalue=context, timer=interval
end

pro envi_mcp_bridge_start, root, session_id
  compile_opt idl2
  if xregistered('envi_mcp_bridge') then message, 'An ENVI MCP bridge is already running in this process'
  if ~stregex(session_id, '^[0-9a-f]{32}$', /boolean) then message, 'Invalid ENVI bridge session ID'
  if ~file_test(root + '/requests', /directory) then message, 'Missing ENVI bridge requests directory'
  if ~file_test(root + '/responses', /directory) then message, 'Missing ENVI bridge responses directory'
  e = envi(/current)
  if ~obj_valid(e) then message, 'Start the ENVI desktop before attaching the bridge'
  view = e.GetView()
  if ~obj_valid(view) then message, 'ENVI has no active desktop view'
  pid = envi_mcp_bridge_pid()
  context = dictionary('root', root, 'session_id', session_id, 'pid', pid, 'last_heartbeat', 0d, 'last_request', 0d)
  base = widget_base(group_leader=e.widget_id, map=0, uvalue=context)
  widget_control, base, /realize, timer=0.05
  xmanager, 'envi_mcp_bridge', base, event_handler='envi_mcp_bridge_event', /no_block
end
