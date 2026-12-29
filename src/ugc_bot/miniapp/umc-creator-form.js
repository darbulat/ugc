(function () {
  'use strict';

  var leafletBase = 'https://unpkg.com/leaflet@1.9.4/dist/';
  var leafletAssets;

  function loadLeafletAsset(asset) {
    return new Promise(function (resolve, reject) {
      var timeout = setTimeout(unavailable, 8000);

      function unavailable() {
        clearTimeout(timeout);
        asset.remove();
        reject(new Error('leaflet_unavailable'));
      }

      asset.onload = function () {
        clearTimeout(timeout);
        resolve();
      };
      asset.onerror = unavailable;
      document.head.appendChild(asset);
    });
  }

  function loadLeaflet() {
    if (!leafletAssets) {
      // Older templates load both assets before this helper runs.
      var eagerStylesheet = document.querySelector('link[href="' + leafletBase + 'leaflet.css"]');
      if (eagerStylesheet && eagerStylesheet.sheet && window.L && typeof window.L.map === 'function') {
        leafletAssets = Promise.resolve(window.L);
        return leafletAssets;
      }
      var stylesheet = document.createElement('link');
      stylesheet.rel = 'stylesheet';
      stylesheet.href = leafletBase + 'leaflet.css';
      stylesheet.crossOrigin = 'anonymous';
      var script = document.createElement('script');
      script.src = leafletBase + 'leaflet.js';
      script.crossOrigin = 'anonymous';
      leafletAssets = Promise.allSettled([loadLeafletAsset(stylesheet), loadLeafletAsset(script)])
        .then(function (results) {
          if (results.every(function (result) { return result.status === 'fulfilled'; }) &&
              window.L && typeof window.L.map === 'function') return window.L;
          stylesheet.remove();
          script.remove();
          leafletAssets = null;
          throw new Error('leaflet_unavailable');
        });
    }
    return leafletAssets;
  }

  function instagramUrl(value) {
    var input = value.trim();
    var match = /^@?([a-z0-9_.]{1,30})$/i.exec(input) ||
      /^(?:https?:\/\/)?(?:www\.)?instagram\.com\/([a-z0-9_.]{1,30})\/?(?:[?#].*)?$/i.exec(input);
    if (!match || match[1] === '.' || match[1] === '..') return '';
    return 'https://instagram.com/' + match[1];
  }

  function bindCity(request, text) {
    var byId = function (id) { return document.getElementById(id); };
    var city = byId('blg-city');
    var region = byId('blg-region');
    var country = byId('blg-country');
    var latitude = byId('blg-lat');
    var longitude = byId('blg-lon');
    var search = byId('blg-city-search');
    var searchButton = byId('btn-blogger-city-search');
    var confirm = byId('btn-blogger-city-confirm');
    var toggle = byId('btn-blogger-city-map');
    var block = byId('block-blogger-city-map');
    var hint = byId('blg-city-map-hint');
    var mapStatus = byId('blg-city-map-status');
    var error = byId('blg-error');
    var map;
    var mapLoading = false;
    var marker;
    var candidate;
    var generation = 0;
    var pending = false;

    var audience = byId('blg-audience-geo');
    var addCity = byId('blg-add-city');
    function refreshCityChoice() {
      if (!addCity) return;
      var name = city.value.trim();
      var places = audience.value.split(',').map(function (part) { return part.trim().toLowerCase(); }).filter(Boolean);
      addCity.hidden = !name || pending || !!candidate || places.length >= 3 || places.includes(name.toLowerCase());
      addCity.textContent = addCity.hidden ? '' : '+ ' + name;
    }
    if (addCity) {
      addCity.onclick = function () {
        refreshCityChoice();
        if (addCity.hidden) return;
        var current = audience.value.trim().replace(/,+$/, '');
        audience.value = (current ? current + ', ' : '') + city.value.trim();
        audience.dispatchEvent(new Event('input', {bubbles:true}));
      };
      audience.addEventListener('input', refreshCityChoice);
    }

    var price = byId('blg-price');
    var options = byId('blg-price-options');
    function refreshPrice() {
      if (!options) return;
      Array.from(options.children).forEach(function (button) {
        button.setAttribute('aria-pressed', String(price.value === button.value));
      });
    }
    function priceOptions(amounts, currency) {
      if (!options || !Array.isArray(amounts)) return;
      options.replaceChildren();
      amounts.forEach(function (amount) {
        var button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn btn-secondary';
        button.value = String(amount);
        button.textContent = amount + ' ' + currency;
        button.onclick = function () {
          price.value = button.value;
          price.dispatchEvent(new Event('input', {bubbles:true}));
        };
        options.append(button);
      });
      refreshPrice();
    }
    if (options) price.addEventListener('input', refreshPrice);
    function refreshChoices() { refreshCityChoice(); refreshPrice(); }

    function setMapStatus(message) {
      if (mapStatus) mapStatus.textContent = message ? text(message) : '';
    }

    function begin() {
      pending = true;
      refreshCityChoice();
      confirm.disabled = true;
      return ++generation;
    }

    function finish(id) {
      if (id !== generation) return;
      pending = false;
      refreshCityChoice();
      confirm.disabled = false;
      if (error.textContent === text('loading')) error.textContent = '';
    }

    var travel = byId('blg-travel');
    var travelInput = byId('blg-travel-search');
    var travelButton = byId('blg-travel-add');
    var travelHint = byId('blg-travel-hint');
    var travelSequence = 0, proposal;
    function english() { return (window._me || {}).locale === 'en'; }
    function workCities() {
      if (!travel) return undefined;
      try { return JSON.parse(travel.value || '[]'); } catch (_) { return []; }
    }
    function refreshTravel() {
      if (!travel) return;
      byId('blg-travel-title').textContent = english() ? 'Where else can you travel?' : 'Куда ещё готовы приехать?';
      travelInput.placeholder = english() ? 'Another city' : 'Ещё один город';
      travelButton.textContent = proposal ? (english() ? 'Add' : 'Добавить') : (english() ? 'Find' : 'Найти');
      var list = byId('blg-travel-list');
      list.replaceChildren();
      workCities().forEach(function (item, i) {
        var remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'btn btn-secondary';
        remove.textContent = [item.city, item.region].filter(Boolean).join(' · ') + '  ×';
        remove.setAttribute('aria-label', (english() ? 'Remove ' : 'Убрать ') + item.city);
        remove.onclick = function () {
          setTravel(workCities().filter(function (_, index) { return index !== i; }));
        };
        list.appendChild(remove);
      });
    }
    function setTravel(items) {
      travel.value = JSON.stringify(items);
      refreshTravel();
      travel.dispatchEvent(new Event('change', {bubbles:true}));
    }
    function clearTravelSearch() {
      travelSequence++;
      proposal = null;
      travelButton.disabled = false;
      travelHint.textContent = '';
      refreshTravel();
    }
    function travelReady() {
      if (!travel || !travelInput.value.trim()) return true;
      travelHint.textContent = english() ? 'Add the city or clear the search' : 'Добавьте город или очистите поиск';
      travelInput.focus();
      return false;
    }
    if (travel) {
      byId('blg-work-locations').hidden = false;
      travelInput.oninput = clearTravelSearch;
      travelInput.onkeydown = function (event) {
        if (event.key === 'Enter') { event.preventDefault(); travelButton.click(); }
      };
      travelButton.onclick = async function () {
        var query = travelInput.value.trim();
        if (!query) { travelInput.focus(); return; }
        var items = workCities();
        if (proposal) {
          var key = function (item) {return [item.city,item.region,item.country].join('|').toLowerCase();};
          if (!items.some(function (item) { return key(item) === key(proposal); })) items.push(proposal);
          travelInput.value = '';
          clearTravelSearch();
          setTravel(items);
          return;
        }
        if (items.length >= 10) { travelHint.textContent = english() ? 'Up to 10 cities' : 'До 10 дополнительных городов'; return; }
        var turn = ++travelSequence;
        travelButton.disabled = true;
        try {
          var place = await request('/geocode/forward', {city:query});
          if (turn !== travelSequence) return;
          if (!place.city || !Number.isFinite(place.lat) || !Number.isFinite(place.lon)) throw new Error('location');
          proposal = {city:place.city, region:place.region || '', country:place.country || '',lat:place.lat,lon:place.lon};
          travelHint.textContent = [proposal.city,proposal.region,proposal.country].filter(Boolean).join(' · ');
          refreshTravel();
        } catch (_) {
          if (turn === travelSequence) travelHint.textContent = text('city_not_found');
        } finally {
          if (turn === travelSequence) travelButton.disabled = false;
        }
      };
      travel.addEventListener('change', refreshTravel);
    }

    function reset(saved) {
      if (travel) {
        travel.value = JSON.stringify(saved || []);
        travelInput.value = '';
        clearTravelSearch();
      }
      candidate = null;
      confirm.hidden = true;
      finish(++generation);
      refreshPrice();
      [region, country, latitude, longitude, search].forEach(function (field) {
        field.value = '';
      });
      if (marker) {
        map.removeLayer(marker);
        marker = null;
      }
      hint.textContent = text('ph_blg_city_map_hint');
      showMap(false);
    }

    function suggest(data, lat, lon) {
      if (!data.city || !Number.isFinite(lat) || !Number.isFinite(lon)) {
        throw new Error('city_missing');
      }
      candidate = {lat: lat, lon: lon, region: data.region, country: data.country};
      city.value = data.city;
      confirm.hidden = false;
      hint.textContent = text('city_selected') + data.city;
      if (map) placeMarker([lat, lon]);
    }

    function placeMarker(point) {
      map.setView(point, 12);
      if (marker) marker.setLatLng(point);
      else marker = window.L.marker(point).addTo(map);
    }

    function lookup(path, input, id, failure) {
      request(path, input).then(function (data) {
        if (id !== generation) return;
        var point = path === '/geocode/reverse' ? input : data;
        suggest(data, point.lat, point.lon);
      }).catch(function () {
        if (id === generation) hint.textContent = text(failure);
      }).finally(function () { finish(id); });
    }

    function showMap(show) {
      block.style.display = show ? 'block' : 'none';
      toggle.setAttribute('aria-expanded', String(show));
      if (!show) {
        setMapStatus();
        return;
      }
      if (map) {
        map.invalidateSize();
        return;
      }
      setMapStatus('loading');
      if (mapLoading) return;
      mapLoading = true;
      loadLeaflet().then(function (leaflet) {
        if (block.style.display === 'none') return;
        map = leaflet.map('blogger-city-map').setView([55.7558, 37.6173], 5);
        leaflet.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
          attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
        }).addTo(map);
        map.on('click', function (event) {
          lookup('/geocode/reverse', {lat: event.latlng.lat, lon: event.latlng.lng}, begin(), 'city_error');
        });
        if (candidate) placeMarker([candidate.lat, candidate.lon]);
        else if (latitude.value && longitude.value) placeMarker([Number(latitude.value), Number(longitude.value)]);
        setMapStatus();
      }).catch(function () {
        if (block.style.display !== 'none') setMapStatus('city_map_unavailable');
      }).finally(function () { mapLoading = false; });
    }

    toggle.addEventListener('click', function () {
      var opening = block.style.display === 'none';
      showMap(opening);
      if (!opening || city.value || pending || !navigator.geolocation) return;
      var id = begin();
      navigator.geolocation.getCurrentPosition(function (position) {
        if (id !== generation) return;
        lookup('/geocode/reverse', {
          lat: position.coords.latitude, lon: position.coords.longitude
        }, id, 'city_error');
      }, function () { finish(id); }, {
        enableHighAccuracy: false, timeout: 5000, maximumAge: 60000
      });
    });

    searchButton.addEventListener('click', function () {
      var query = search.value.trim();
      if (!query) {
        hint.textContent = text('city_enter');
        return;
      }
      lookup('/geocode/forward', {city: query}, begin(), 'city_not_found');
    });

    search.addEventListener('keydown', function (event) {
      if (event.key !== 'Enter') return;
      event.preventDefault();
      searchButton.click();
    });

    confirm.addEventListener('click', function () {
      if (!candidate || pending) return;
      region.value = candidate.region || '';
      country.value = candidate.country || '';
      latitude.value = String(candidate.lat);
      longitude.value = String(candidate.lon);
      candidate = null;
      confirm.hidden = true;
      refreshCityChoice();
      if (error.textContent === text('city_confirm_required')) error.textContent = '';
      showMap(false);
      toggle.focus();
      city.closest('form').dispatchEvent(new Event('change', {bubbles: true}));
    });

    return {
      reset: reset,
      priceOptions: priceOptions,
      refreshChoices: refreshChoices,
      workCities: workCities, travelReady: travelReady, refreshTravel: refreshTravel,
      get pending() { return pending; },
      get needsConfirmation() { return !!candidate; }
    };
  }

  function bindVerificationCopy(text) {
    var code = document.getElementById('instagram-verification-code');
    var button = document.getElementById('btn-instagram-copy');
    var status = document.getElementById('instagram-copy-status');
    var generation = 0;

    button.addEventListener('click', async function () {
      var value = code.value;
      if (!value) return;
      var current = generation;
      button.disabled = true;
      status.textContent = '';
      var copied = false;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(value);
          copied = true;
        }
      } catch (_) {
        // Some messenger webviews deny the Clipboard API.
      }
      if (current !== generation) return;
      if (!copied) {
        code.focus();
        code.select();
        code.setSelectionRange(0, value.length);
        try { copied = document.execCommand('copy'); } catch (_) {}
      }
      status.textContent = text(copied ? 'instagram_code_copied' : 'instagram_code_manual');
      button.disabled = false;
    });

    return function setCode(value) {
      generation += 1;
      code.value = value || '';
      button.disabled = !code.value;
      status.textContent = '';
    };
  }

  window.UMCCreatorForm = {
    loadsLeafletOnDemand: true,
    instagramUrl: instagramUrl,
    bindCity: bindCity,
    bindVerificationCopy: bindVerificationCopy
  };
})();
